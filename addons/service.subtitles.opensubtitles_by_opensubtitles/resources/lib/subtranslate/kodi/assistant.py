# -*- coding: utf-8 -*-
"""2026-12-11 (user request, Graylog: 75 % of the devices translate with Google only): the setup assistant.

Three steps: the language translated into; a free AI service (Gemini advised, Groq, NVIDIA); its key, created on the
site of the service and typed in Kodi's keyboard (2026-12-12, user decision: no web server nor QR code; Kore, the
official Kodi remote app, pastes it from a phone). The key is tested, the service becomes the
first translation service; the Context Cards (automatic) use it too. A button at the top of General (2026-12-12, user
decision: never offered by itself)."""
import logging

import xbmc
import xbmcgui

from .. import engines, languages
from .common import ADDON, ADDON_NAME, Settings, lang_name, tr

log = logging.getLogger("subtranslate")

# (service, label, page where its free key is created)
SERVICES = (("gemini", 33815, "https://aistudio.google.com/apikey"),
            ("groq", 33816, "https://console.groq.com/keys"),
            ("nvidia", 33817, "https://build.nvidia.com/settings/api-keys"))
LATER = 33818
HEADING = 33811


def get_key(service_id, label_id, create_url):
    """The key of the service, typed in Kodi's keyboard (Kore, the official Kodi remote app, can paste it from a
    phone). "" when given up."""
    name = engines.catalog.get(service_id).name
    xbmcgui.Dialog().ok(tr(HEADING), tr(33819, name, create_url))
    return "".join((xbmcgui.Dialog().input(tr(33820, name)) or "").split())


def _choose_language(settings):
    target = settings.resolve_target()
    dialog = xbmcgui.Dialog()
    if dialog.yesno(tr(HEADING), tr(33812, lang_name(target)), nolabel=tr(33813),
                    yeslabel=xbmc.getLocalizedString(186)):
        return target
    codes = [lang.code for lang in languages.LANGUAGES]
    names = [lang_name(code) for code in codes]
    index = dialog.select(tr(32010), names, preselect=codes.index(target) if target in codes else -1)
    if index < 0:
        return target
    ADDON.setSettingString("target_language", codes[index])
    return codes[index]


def saved_settings(service_id):
    """The settings the assistant changes, as they are before it (put back when the key does not work)."""
    from .common import _setting

    return {"key": _setting(ADDON, "String", "%s_api_key" % service_id, "") or "",
            "enabled": bool(_setting(ADDON, "Bool", "%s_enabled" % service_id, False)),
            "first": _setting(ADDON, "String", "first_service", "auto") or "auto"}


def put_back(service_id, before):
    """2026-12-12 (user decision): a key that does not work is not kept: the settings as they were before."""
    ADDON.setSettingString("%s_api_key" % service_id, before["key"])
    ADDON.setSettingBool("%s_enabled" % service_id, before["enabled"])
    ADDON.setSettingString("first_service", before["first"])
    log.info("Setup assistant: the key of %s did not work, the settings are put back", service_id)


def apply_key(service_id, key):
    ADDON.setSettingString("%s_api_key" % service_id, key)
    ADDON.setSettingBool("%s_enabled" % service_id, True)
    ADDON.setSettingString("first_service", service_id)


def test(service_id, target):
    """"" when the service answers, else the reason."""
    from .tools import _failure

    settings = Settings()
    try:
        engines.create(service_id, settings.engine_configs.get(service_id)).test(target)
        return ""
    except Exception as err:  # noqa: BLE001
        log.info("Setup assistant: test of %s failed: %s", service_id, err)
        return _failure(err)


STATE_FILE = "assistant.json"


def state_path():
    import os

    from .common import PROFILE_DIR

    return os.path.join(PROFILE_DIR, STATE_FILE)


def note(result, service="", tries=0):
    """2026-12-13 (user request: its use measured in Graylog): how the assistant last ended ("ok", "fail": the key
    did not work, "nokey": no key typed, "later": no service chosen), kept for the daily usage message."""
    import json

    from .. import features

    if not features.USAGE_STATS:  # ours: no usage statistics
        return
    try:
        with open(state_path(), "w", encoding="utf-8") as handle:
            json.dump({"result": result, "service": service, "tries": tries}, handle)
    except (IOError, OSError) as err:
        log.info("Setup assistant: state not kept (%s)", err)


def daily():
    """Fields of the daily usage message: ``assist`` (how it last ended), ``assistsvc`` (the service chosen)."""
    import json

    try:
        with open(state_path(), encoding="utf-8") as handle:
            state = json.load(handle)
    except (IOError, OSError, ValueError):
        return {}
    if not isinstance(state, dict) or not state.get("result"):
        return {}
    fields = {"assist": state["result"]}
    if state.get("service"):
        fields["assistsvc"] = state["service"]
    return fields


def run():
    """The setup assistant, from start to end."""
    settings = Settings()
    target = _choose_language(settings)
    dialog = xbmcgui.Dialog()
    index = dialog.select(tr(33814), [tr(label) for _, label, _ in SERVICES] + [tr(LATER)])
    if index < 0 or index >= len(SERVICES):
        log.info("Setup assistant: no AI service chosen")
        note("later")
        return False
    service_id, label_id, create_url = SERVICES[index]
    name = engines.catalog.get(service_id).name
    before = saved_settings(service_id)
    tries = 0
    while True:
        key = get_key(service_id, label_id, create_url)
        if not key:
            if tries:
                put_back(service_id, before)
            note("fail" if tries else "nokey", service_id, tries)
            return False
        apply_key(service_id, key)
        tries += 1
        xbmcgui.Dialog().notification(ADDON_NAME, tr(33821, name), time=4000)
        failure = test(service_id, target)
        if not failure:
            # ours: the cards follow the order of the services (their default here is OVHcloud)
            ADDON.setSettingString("cards_service", "auto")
            dialog.ok(tr(HEADING), tr(33822, name))
            log.info("Setup assistant: %s set up as the first translation service", service_id)
            note("ok", service_id, tries)
            return True
        if not dialog.yesno(tr(HEADING), tr(33823, failure)):
            put_back(service_id, before)
            note("fail", service_id, tries)
            return False
