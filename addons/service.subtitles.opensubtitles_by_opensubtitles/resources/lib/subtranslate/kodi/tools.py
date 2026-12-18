# -*- coding: utf-8 -*-
"""Actions run from the settings dialog (RunScript):

- ``test <engine_id>``: check an engine configuration (key, quota);
- ``test_services``: test every enabled translation service, in the order they are used;
- ``clear_cache``: delete cached translations;
- ``help <topic>``: one page of the detailed help (settings > Help);
- ``set_default``: make SubTranslate Kodi's default subtitle service (movies and TV shows).
"""
import logging
import sys

import xbmcgui

from .. import engines
from ..cache import Cache
from . import engine_health
from .common import (
    ADDON_NAME,
    PROFILE_DIR,
    Settings,
    error_message,
    lang_name,
    load_history,
    load_usage,
    notify,
    setup_logging,
    tr,
    watch_model,
)

log = logging.getLogger("subtranslate")


def _failure(err):
    """Localized reason of a failed test, followed by the technical detail."""
    from ..http import NetworkError

    code = "network" if isinstance(err, NetworkError) else getattr(err, "code", None)
    reason = error_message(code, str(err)) if code else tr(32219)
    return "%s\n%s" % (reason, tr(32701, err))


def test_engine(engine_id, settings):
    engine = watch_model(engines.create(engine_id, settings.engine_configs.get(engine_id)))
    heading = "%s - %s" % (ADDON_NAME, engine.name)
    try:
        result = engine.test(settings.resolve_target())
        engine_health.record_success(engine_id)  # works again: back in the chain
        if engine_id == "deepl":
            detail = tr(32644, _number(result[0]), _number(result[1]))
        else:
            detail = tr(32702, result) + _model_note(engine, settings.engine_configs.get(engine_id))
        xbmcgui.Dialog().ok(heading, "%s\n%s" % (tr(32700), detail))
    except Exception as err:  # show any failure to the user
        log.warning("Test of %s failed: %s", engine_id, err)
        xbmcgui.Dialog().ok(heading, _failure(err))


def _category_of(service_id):
    """Settings tab of a service: "ai" (AI services) or "services" (Translation services)."""
    service = engines.catalog.get(service_id)
    return "ai" if service is not None and service.section.startswith("ai") else "services"


SETTINGS_START_BUTTONS = -200


def reopen_settings(category_id):
    """Open the settings again on a tab (0.26.0). The test and model buttons close the settings dialog so
    that Kodi saves what was just typed (a script only reads saved settings), then come back here."""
    import os
    import xml.etree.ElementTree as ET

    import xbmc
    import xbmcaddon

    from . import ADDON_ID

    xbmc.executebuiltin("Addon.OpenSettings(%s)" % ADDON_ID)
    try:
        path = os.path.join(xbmcaddon.Addon(ADDON_ID).getAddonInfo("path"), "resources", "settings.xml")
        ids = [c.get("id") for c in ET.parse(path).getroot().iter("category")]
        index = ids.index(category_id)
    except Exception:  # the first tab, then
        return
    monitor = xbmc.Monitor()
    for _ in range(40):  # up to 4 seconds for the dialog to open
        if xbmc.getCondVisibility("Window.IsVisible(addonsettings)"):
            break
        if monitor.waitForAbort(0.1):
            return
    monitor.waitForAbort(0.3)  # let the dialog create its controls
    # Category buttons of Kodi's settings dialog: CONTROL_SETTINGS_START_BUTTONS = -200 (Kodi 18 and later,
    # GUIDialogSettingsBase.h); focusing one shows its tab.
    xbmc.executebuiltin("SetFocus(%d)" % (SETTINGS_START_BUTTONS + index))


def _service_label(service_id):
    """Name of a service as shown in the settings (strings 33010 and following, catalog order)."""
    return tr(engines.catalog.get(service_id).strings[0])


def _service_line(position, service_id, settings, target):
    """One line of "Test all services": position, name, result."""
    if not settings.configured(service_id):
        return "%d. %s: %s" % (position, _service_label(service_id), tr(32548))
    config = settings.engine_configs.get(service_id)
    engine = watch_model(engines.create(service_id, config))
    try:
        result = engine.test(target)
        engine_health.record_success(service_id)
        if service_id == "deepl":
            detail = tr(32644, _number(result[0]), _number(result[1]))
        else:
            detail = result + _model_note(engine, config)
        return "%d. %s: %s - %s" % (position, engine.name, tr(32700), detail)
    except Exception as err:
        log.warning("Test of %s failed: %s", service_id, err)
        engine_health.record_failure(service_id, config, err)
        return "%d. %s: [B]%s[/B] - %s" % (position, engine.name, engine_health.reason_text(err), err)


def _model_note(engine, config):
    """" - model: auto (llama-4.1-70b-versatile)" when the model is chosen automatically (0.31.0)."""
    saved = ((config or {}).get("model") or "").strip().lower()
    if saved == "auto" or getattr(engine, "_forced_model", None):
        return "\n" + tr(32063) + ": " + tr(33222, engine.model)
    return ""


def choose_model(service_id, settings):
    """List the models of an AI service (with the saved key) and save the one picked (0.26.0). The model
    field is not editable: the first entry goes back to the suggested model; a service that does not list
    its models gets the name typed on the keyboard."""
    import xbmcaddon

    from . import ADDON_ID

    service = engines.catalog.get(service_id)
    engine = engines.create(service_id, settings.engine_configs.get(service_id))
    heading = "%s - %s" % (ADDON_NAME, engine.name)
    try:
        names = engine.models()
    except Exception as err:  # key refused, no answer...
        log.warning("Models of %s: %s", service_id, err)
        xbmcgui.Dialog().ok(heading, _failure(err))
        return
    current = settings.engine_configs.get(service_id, {}).get("model") or ""
    if names:
        free = getattr(engine, "free_models", frozenset())
        automatic = service.section != "ai_local" and service_id != "custom"  # not the user's own server
        labels = [tr(33220)] if automatic else []  # 0.31.0: the best model of the list, chosen each time
        labels += [tr(33094, engine.default_model or tr(33095))]  # back to the suggested model
        labels += [tr(33093, name) if name in free else name for name in names]  # OpenRouter: "free" first
        first = 2 if automatic else 1
        if current.lower() == "auto" and automatic:
            preselect = 0
        else:
            preselect = names.index(current) + first if current in names else (first - 1 if not current else -1)
        index = xbmcgui.Dialog().select(heading, labels, preselect=preselect)
        if index < 0:
            return
        if automatic and index == 0:
            chosen = "auto"
        else:
            chosen = names[index - first] if index >= first else ""
    else:
        chosen = xbmcgui.Dialog().input(tr(33091), current)
        if chosen is None or chosen == current:
            return
        chosen = chosen.strip()
    xbmcaddon.Addon(ADDON_ID).setSettingString(service.prefix + "_model", chosen)
    notify(tr(33092, tr(33222, getattr(engine, "auto_model", lambda: "")()) if chosen == "auto" else
              (chosen or engine.default_model or tr(33095))))


def manage_set_aside(settings):
    """Window of the services set aside (0.29.0): test them again (those that answer are put back), put
    them all back, or put one back. Back to the list after each action; closes when none is left."""
    target = settings.resolve_target()
    while True:
        aside = engine_health.set_aside(settings)
        if not aside:
            notify(tr(33206))
            return
        lines = [tr(33202), tr(33203)] + [
            tr(33204, _service_label(sid), engine_health.reason_text(reason), engine_health.until_text(until))
            for sid, until, reason in aside]
        index = xbmcgui.Dialog().select(tr(33200), lines)
        if index < 0:
            return
        if index == 0:  # test them again
            progress = xbmcgui.DialogProgress()
            progress.create(tr(33200), "")
            results = []
            try:
                for position, (sid, _, _) in enumerate(aside, 1):
                    if progress.iscanceled():
                        break
                    progress.update(int((position - 1) * 100 / len(aside)), _service_label(sid))
                    results.append(_service_line(position, sid, settings, target))
            finally:
                progress.close()
            xbmcgui.Dialog().textviewer(tr(33200), "\n".join(results))
        elif index == 1:  # all of them
            for sid, _, _ in aside:
                engine_health.put_back(sid)
            notify(tr(33208, ", ".join(_service_label(sid) for sid, _, _ in aside)))
            return
        else:
            sid = aside[index - 2][0]
            engine_health.put_back(sid)
            notify(tr(33208, _service_label(sid)))


def test_services(settings):
    """Test every enabled service, in the order they are used (puts back those that work again)."""
    enabled = settings.ordered_services()
    heading = "%s - %s" % (ADDON_NAME, tr(33053))
    if not enabled:
        xbmcgui.Dialog().ok(heading, tr(33067))
        return
    target = settings.resolve_target()
    progress = xbmcgui.DialogProgress()
    progress.create(heading, "")
    lines = [tr(33059), ""]
    try:
        for position, service_id in enumerate(enabled, 1):
            if progress.iscanceled():
                break
            progress.update(int((position - 1) * 100 / len(enabled)), _service_label(service_id))
            lines.append(_service_line(position, service_id, settings, target))
    finally:
        progress.close()
    xbmcgui.Dialog().textviewer(heading, "\n".join(lines))


def _provider_line(provider):
    """One line of the sources test: configured? reachable? results on a known episode?"""
    from .. import providers

    if not provider.configured:
        return "%s: %s" % (provider.name, tr(32548))
    try:
        count = provider.test()
        if getattr(provider, "auto_disable", False):
            from . import health

            health.reset(provider.id)  # works again: back in the searches
        if count is None:  # the source only checks the connection
            return "%s: %s" % (provider.name, tr(32700))
        line = tr(32512, provider.name, count)
        if provider.id == "opensubtitles":
            from . import online

            line += " - " + online.opensubtitles_left_text(provider, ask=True)
        return line
    except Exception as err:
        log.warning("Test of %s failed: %s", provider.id, err)
        if providers._is_unreachable(err):
            return tr(32513, provider.name, "%s - %s" % (tr(32514), err))
        return tr(32515, provider.name, err)


def test_provider(provider_id, settings):
    provider = settings.provider(provider_id)
    xbmcgui.Dialog().ok("%s - %s" % (ADDON_NAME, provider.name), _provider_line(provider))


def test_sources(settings):
    from .. import providers

    lines = []
    for provider_id in providers.PROVIDERS:
        lines.append(_provider_line(settings.provider(provider_id)))
    xbmcgui.Dialog().textviewer("%s - %s" % (ADDON_NAME, tr(32534)), "\n".join(lines))


def manage_sources_set_aside(settings):
    """Window of the sources switched off after failures in a row (0.29.0): test them again (those that
    answer are put back), put them all back, or put one back."""
    from . import health

    while True:
        aside = settings.switched_off()
        if not aside:
            notify(tr(33214))
            return
        lines = [tr(33215), tr(33203)] + [
            tr(33204, provider.name, tr(33216, health.state(provider.id)[0]), engine_health.until_text(retry))
            for provider, retry in aside]
        index = xbmcgui.Dialog().select(tr(33210), lines)
        if index < 0:
            return
        if index == 0:  # test them again: a success puts the source back
            progress = xbmcgui.DialogProgress()
            progress.create(tr(33210), "")
            results = []
            try:
                for position, (provider, _) in enumerate(aside, 1):
                    if progress.iscanceled():
                        break
                    progress.update(int((position - 1) * 100 / len(aside)), provider.name)
                    results.append(_provider_line(provider))
            finally:
                progress.close()
            xbmcgui.Dialog().textviewer(tr(33210), "\n".join(results))
        elif index == 1:
            for provider, _ in aside:
                health.put_back(provider.id)
            notify(tr(33217, ", ".join(provider.name for provider, _ in aside)))
            return
        else:
            provider = aside[index - 2][0]
            health.put_back(provider.id)
            notify(tr(33217, provider.name))


def show_history():
    entries = load_history()
    if not entries:
        xbmcgui.Dialog().ok(ADDON_NAME, tr(32538))
        return
    blocks = []
    for e in entries:
        blocks.append("%s  %s\n    %s\n    %s > %s · %s · %s" % (
            e.get("date", ""), e.get("video") or "-", tr(32530, e.get("origin", "")),
            lang_name(e.get("source")) if e.get("source") else "?", lang_name(e.get("target")),
            ", ".join(e.get("engines", [])), e.get("cues", "")))
    xbmcgui.Dialog().textviewer("%s - %s" % (ADDON_NAME, tr(32536)), "\n\n".join(blocks))


def _number(value):
    return "{:,}".format(int(value)).replace(",", " ")


def show_usage(settings):
    """Characters translated per month and service, and the live DeepL quota."""
    data = load_usage()
    lines = []
    for month in sorted(data, reverse=True):
        lines.append(month)
        for engine_name, chars in sorted(data[month].items(), key=lambda kv: -kv[1]):
            lines.append("    %s : %s" % (engine_name, tr(32643, _number(chars))))
    if not lines:
        lines.append(tr(32642))
    if settings.engine_configs.get("deepl", {}).get("api_key"):
        try:
            used, limit = engines.create("deepl", settings.engine_configs["deepl"]).usage()
            lines += ["", tr(32644, _number(used), _number(limit))]
        except Exception as err:
            lines += ["", "DeepL: %s" % err]
    xbmcgui.Dialog().textviewer("%s - %s" % (ADDON_NAME, tr(32640)), "\n".join(lines))


# Help category of the settings: topic -> (title string, text string).
HELP_TOPICS = {
    "start": (32900, 32902),
    "results": (32903, 32905),
    "languages": (32906, 32908),
    "engines": (32909, 32911),
    "sources": (32912, 32914),
    "bilingual": (32915, 32917),
    "trouble": (32918, 32920),
    "limits": (33223, 33225),  # 0.32.0: a table, shown in a fixed-width font
    "cards": (33337, 33339),  # Context Cards (0.37.0)
    "ear": (33486, 33487),  # synchronise by ear (0.40.3~beta1)
}


# Help > "AI services: setup and models" (0.26.0): a menu of pages, (title string, text string).
AI_HELP_PAGES = [
    ("ai_start", 33101, 33103),
    ("ai_gemini", 33104, 33106),
    ("ai_groq", 33107, 33109),
    ("ai_openrouter", 33110, 33112),
    ("ai_mistral", 33113, 33115),
    ("ai_more_free", 33139, 33141),
    ("ai_paid", 33116, 33118),
    ("ai_local", 33119, 33121),
]


def show_ai_help():
    """Menu of the AI help pages; back to the menu after each page."""
    while True:
        index = xbmcgui.Dialog().select(tr(33100), [tr(title) for _, title, _ in AI_HELP_PAGES])
        if index < 0:
            return
        _, title_id, text_id = AI_HELP_PAGES[index]
        xbmcgui.Dialog().textviewer("%s - %s" % (ADDON_NAME, tr(title_id)), tr(text_id))


# feature/lektor (VoiceOver 0.6.2, user request: detailed help for everyone): the pages of the voice-over help.
VOICE_HELP_PAGES = [(33601, 33602), (33603, 33604), (33605, 33606), (33607, 33608), (33609, 33610)]


def show_voice_help():
    """Menu of the voice-over help pages; back to the menu after each page."""
    while True:
        index = xbmcgui.Dialog().select(tr(33596), [tr(title) for title, _ in VOICE_HELP_PAGES])
        if index < 0:
            return
        title_id, text_id = VOICE_HELP_PAGES[index]
        xbmcgui.Dialog().textviewer("%s - %s" % (ADDON_NAME, tr(title_id)), tr(text_id))


def show_help(topic):
    """One page of the detailed help (settings > Help)."""
    if topic == "ai":
        return show_ai_help()
    if topic == "voiceover":
        return show_voice_help()
    title_id, text_id = HELP_TOPICS.get(topic, HELP_TOPICS["start"])
    if topic == "limits":  # columns aligned with spaces: fixed-width font
        xbmcgui.Dialog().textviewer("%s - %s" % (ADDON_NAME, tr(title_id)), tr(text_id), usemono=True)
        return
    text = tr(text_id)
    from .. import features

    if topic == "start" and features.USAGE_STATS:  # 0.40.5~beta4: the note on the usage statistics, at the end
        text += "[CR][CR][I]%s[/I]" % tr(33497)
    xbmcgui.Dialog().textviewer("%s - %s" % (ADDON_NAME, tr(title_id)), text)


def run(argv=None):
    argv = argv or sys.argv
    settings = Settings()
    setup_logging(settings.debug)
    action = argv[1] if len(argv) > 1 else ""
    if action == "test" and len(argv) > 2:
        test_engine(argv[2], settings)
        reopen_settings(_category_of(argv[2]))
    elif action == "models" and len(argv) > 2:
        choose_model(argv[2], settings)
        reopen_settings(_category_of(argv[2]))
    elif action == "set_aside":
        manage_set_aside(settings)
        reopen_settings(argv[2] if len(argv) > 2 else "services")
    elif action == "test_services":
        test_services(settings)
        reopen_settings(argv[2] if len(argv) > 2 else "services")
    elif action == "test_provider" and len(argv) > 2:
        test_provider(argv[2], settings)
    elif action == "sources_set_aside":
        manage_sources_set_aside(settings)
    elif action == "test_sources":
        test_sources(settings)
    elif action == "history":
        show_history()
    elif action == "usage":
        show_usage(settings)
    elif action == "set_default":
        from .common import make_default_service

        notify(tr(32941) if make_default_service() else tr(32942))
    elif action == "cards_now":  # Context Cards (0.37.0): made by the service for the subtitle shown
        from .common import notify_service, service_running

        if service_running():
            notify_service("cards_now", {})
            notify(tr(33346), time_ms=4000, in_box=True)
    elif action == "voiceover_test":  # feature/lektor, step 1: can a sound be heard over the video?
        from .common import notify_service, service_running
        from .voiceover import ask

        ask(service_running, notify_service)
    elif action in ("vo_choose", "vo_test", "vo_connect"):  # feature/lektor, step 2: the voice
        from . import voiceover

        if action == "vo_choose":
            voiceover.choose_voice()
        elif action == "vo_connect":  # 0.41.2: "Test the connection"
            voiceover.test_connection()
        else:
            voiceover.test_voice()
        voiceover.refresh_quota()  # 2026-12-02: the free allowance of the voice chosen
        reopen_settings("voiceover")
    elif action == "vo_clear":  # feature/lektor 0.5.3: "Clear the voice-over cache"
        from . import voiceover

        notify(tr(voiceover.CACHE_CLEARED, "%.1f" % (voiceover.clear_cache() / 1048576.0)))
    elif action == "help":
        show_help(argv[2] if len(argv) > 2 else "start")
    elif action == "clear_cache":
        import os

        Cache(os.path.join(PROFILE_DIR, "cache")).clear()
        notify(tr(32218))
    elif action == "assistant":  # 2026-12-11 (user request): the setup assistant (language, free AI key)
        from . import assistant

        assistant.run()
