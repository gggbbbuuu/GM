# -*- coding: utf-8 -*-
"""Voice-over ("lektor", branch feature/lektor, prototype): the subtitles read aloud over the video.

Step 1 (technical test): can Kodi play an add-on's sound over the video? ``xbmc.playSFX`` goes through Kodi's
interface sounds, which are played during playback only with Settings > System > Audio > "Play GUI sounds" set
to "Always" (default: only when playback is stopped), and never while the sound goes untouched to the amplifier
(passthrough: Dolby / DTS). The test plays 3 tones, then asks whether they were heard; what it finds is written
to Kodi's log in any case (not only with the add-on's debug logging), for the decision to go on or stop.

VoiceOver 0.1.2 (user's test on Windows: nothing heard; the log showed the video paused during the whole test,
Kodi pausing it while the subtitle window is open): the test is run by the service once the video plays again,
the subtitle window and the settings closed; the tone is longer and louder (0.6 s instead of 0.12 s).
"""
import logging
import os
import threading
import time

import xbmc
import xbmcgui

from . import ADDON_ID

log = logging.getLogger("subtranslate")

GUI_SOUNDS = "audiooutput.guisoundmode"  # 0 never, 1 only when playback is stopped (default), 2 always
GUI_ALWAYS = 2
# VoiceOver 0.1.3 (user: "Always" was answered and still nothing heard): Kodi's interface sound player is switched
# off as a whole while Settings > Interface > Skin > "Navigation sounds" is "None" (empty value), playSFX included.
SOUND_SKIN = "lookandfeel.soundskin"
SOUND_SKIN_DEFAULT = "resource.uisounds.kodi"  # Kodi's own sounds (its default; "SKINDEFAULT" is an old value)
# VoiceOver 0.1.5 (user: still nothing heard, even Kodi's own click): Kodi multiplies every add-on sound by
# Settings > System > Audio > "GUI sounds volume" (Advanced level, 0-100, default 100; GUIAudioManager.cpp).
GUI_VOLUME = "audiooutput.guisoundvolume"
PASSTHROUGH = "audiooutput.passthrough"
TONE = os.path.join("resources", "media", "voiceover-test.wav")  # 660 Hz, 0.6 s, 44.1 kHz mono
TONE_48K = os.path.join("resources", "media", "voiceover-test-48k.wav")  # 880 Hz, 0.6 s, 48 kHz stereo
SOUND_EVERY = 2.0  # seconds between the test sounds
WAIT_FOR_PLAYBACK = 180  # seconds: the user closes the windows and plays the video again
SETTLE = 2.0  # seconds after the video plays again
# Codecs Kodi can send untouched to the amplifier (no sound of the add-on can be mixed with them then)
BITSTREAM_CODECS = ("ac3", "eac3", "dts", "dtshd_ma", "dtshd_hra", "dca", "truehd")

TAB = 33524
QUESTION_GUI_SOUNDS = 33528
WARN_PASSTHROUGH = 33529
NOT_PLAYING = 33530
QUESTION_HEARD = 33531
RESULT_OK = 33532
RESULT_NOT_HEARD = 33533
STARTS_WHEN_PLAYING = 33535
NOT_STARTED = 33536
QUESTION_SOUND_SKIN = 33537
QUESTION_GUI_VOLUME = 33542
QUESTION_WHICH = 33538
LABEL_KODI_SOUND = 33539
LABEL_TONE_48K = 33540
LABEL_TONE_44K = 33541


def _kodi_log(text):
    """Always in kodi.log (the add-on's own logger writes its info lines only with its debug logging)."""
    xbmc.log("[%s] Voice-over: %s" % (ADDON_ID, text), xbmc.LOGINFO)


def state():
    """What decides whether a sound can be heard over the video (also logged by the test)."""
    from .common import kodi_setting

    try:
        playing = bool(xbmc.Player().isPlayingVideo())
    except Exception:  # noqa: BLE001
        playing = False
    try:
        mode = int(kodi_setting(GUI_SOUNDS))
    except (TypeError, ValueError):
        mode = None
    codec = (xbmc.getInfoLabel("VideoPlayer.AudioCodec") or "").lower() if playing else ""
    return {
        "playing": playing,
        "paused": bool(playing and xbmc.getCondVisibility("Player.Paused")),
        "gui_sounds": mode,
        "passthrough": bool(kodi_setting(PASSTHROUGH)),
        "audio_codec": codec,
        "bitstream": codec in BITSTREAM_CODECS,
        "sound_skin": kodi_setting(SOUND_SKIN),
        "gui_volume": kodi_setting(GUI_VOLUME),
        "volume": xbmc.getInfoLabel("Player.Volume"),
        "muted": bool(xbmc.getCondVisibility("Player.Muted")),
    }


def set_sound_skin_default():
    from .common import jsonrpc

    return jsonrpc("Settings.SetSettingValue", setting=SOUND_SKIN, value=SOUND_SKIN_DEFAULT) is True


def set_gui_volume_full():
    from .common import jsonrpc

    return jsonrpc("Settings.SetSettingValue", setting=GUI_VOLUME, value=100) is True


def set_gui_sounds_always():
    from .common import jsonrpc

    return jsonrpc("Settings.SetSettingValue", setting=GUI_SOUNDS, value=GUI_ALWAYS) is True


def playing_freely():
    """The video plays, not paused, with no window of the add-on over it (Kodi pauses the video while the
    subtitle window is open)."""
    try:
        if not xbmc.Player().isPlayingVideo():
            return False
    except Exception:  # noqa: BLE001
        return False
    return not any(xbmc.getCondVisibility(c) for c in (
        "Player.Paused", "Window.IsActive(10153)", "Window.IsVisible(addonsettings)"))


def run_when_playing(aborted=None, sleep=None, clock=None):
    """Asked from the subtitle window or the settings (service): waits for the video to play again, then runs the
    test. Returns its result, or None when the video did not play again in time."""
    sleep = sleep or time.sleep
    clock = clock or time.time
    aborted = aborted or (lambda: False)
    until = clock() + WAIT_FOR_PLAYBACK
    while clock() < until:
        if aborted():
            return None
        if playing_freely():
            sleep(SETTLE)
            if playing_freely():
                return sound_test(sleep=sleep, clock=clock)
        sleep(0.5)
    _kodi_log("sound test: not started, the video did not play again within %d s" % WAIT_FOR_PLAYBACK)
    from .common import notify, tr

    notify(tr(NOT_STARTED), time_ms=8000)
    return None


def ask(service_running, notify_service):
    """The test asked by the user: by the service, once the video plays (the windows closed), when possible."""
    from .common import notify, tr

    try:
        playing = bool(xbmc.Player().isPlayingVideo())
    except Exception:  # noqa: BLE001
        playing = False
    if playing and service_running():
        notify_service("voiceover_test", {})
        notify(tr(STARTS_WHEN_PLAYING), time_ms=8000)
        return None
    return sound_test()


def sound_test(sleep=None, clock=None):
    """Plays the tones and asks whether they were heard. Returns True when they were."""
    from .common import ADDON_NAME, ADDON_PATH, tr

    sleep = sleep or time.sleep
    clock = clock or time.time
    dialog = xbmcgui.Dialog()
    heading = "%s - %s" % (ADDON_NAME, tr(TAB))
    found = state()
    _kodi_log("sound test: before %s" % found)
    if not found["playing"]:
        dialog.ok(heading, tr(NOT_PLAYING))
    if found["passthrough"] and (found["bitstream"] or not found["playing"]):
        dialog.ok(heading, tr(WARN_PASSTHROUGH))
    if found["gui_sounds"] != GUI_ALWAYS:
        if dialog.yesno(heading, tr(QUESTION_GUI_SOUNDS)):
            _kodi_log("sound test: Play GUI sounds set to Always: %s" % set_gui_sounds_always())
        else:
            _kodi_log("sound test: Play GUI sounds left as is")
        sleep(1.0)
    if found["sound_skin"] == "":  # "None": no interface sound at all
        if dialog.yesno(heading, tr(QUESTION_SOUND_SKIN)):
            _kodi_log("sound test: Navigation sounds set to Skin default: %s" % set_sound_skin_default())
        else:
            _kodi_log("sound test: Navigation sounds left on None")
        sleep(1.0)
    try:
        gui_volume = int(found["gui_volume"])
    except (TypeError, ValueError):
        gui_volume = None
    if gui_volume is not None and gui_volume < 100:
        if dialog.yesno(heading, tr(QUESTION_GUI_VOLUME, "%d%%" % gui_volume)):
            _kodi_log("sound test: GUI sounds volume set to 100%%: %s" % set_gui_volume_full())
        else:
            _kodi_log("sound test: GUI sounds volume left at %d%%" % gui_volume)
        sleep(1.0)
    sounds = test_sounds(found, ADDON_PATH)
    debug_before = _debug_log(True)  # 0.1.4: Kodi's own messages on the sounds, for the test only
    calls = []
    try:
        for _, path in sounds:
            started = clock()
            xbmc.playSFX(path, False)
            calls.append(round((clock() - started) * 1000))
            sleep(SOUND_EVERY)
        during = state()
    finally:
        if debug_before is False:
            _debug_log(False)
    chosen = dialog.multiselect(tr(QUESTION_WHICH), [tr(label) for label, _ in sounds]) or []
    heard = bool(chosen)
    _kodi_log("sound test: heard %s of %s, playSFX calls %s ms, during %s" % (
        [os.path.basename(sounds[i][1]) for i in chosen], [p for _, p in sounds], calls, during))
    if heard:
        dialog.ok(heading, tr(RESULT_OK))
    else:
        dialog.ok(heading, "%s[CR][CR][I]%s[/I]" % (tr(RESULT_NOT_HEARD), summary(during)))
    return heard


def test_sounds(found, addon_path):
    """0.1.4 (user: still nothing heard, every setting right): 3 different sounds, to tell a sound file Kodi cannot
    play from no add-on sound at all: Kodi's own navigation sound, the tone at 48 kHz stereo (as the output), the
    tone at 44.1 kHz mono."""
    sounds = []
    own = kodi_sound(found.get("sound_skin"))
    if own:
        sounds.append((LABEL_KODI_SOUND, own))
    sounds.append((LABEL_TONE_48K, os.path.join(addon_path, TONE_48K)))
    sounds.append((LABEL_TONE_44K, os.path.join(addon_path, TONE)))
    return sounds


def kodi_sound(skin):
    """A .wav of Kodi's navigation sounds (click.wav first), or None."""
    import xbmcaddon
    import xbmcvfs

    if not skin or skin == "SKINDEFAULT":  # old value: the sounds of the skin
        folder = xbmcvfs.translatePath("special://skin/sounds/")
    else:
        try:
            folder = os.path.join(xbmcvfs.translatePath(xbmcaddon.Addon(skin).getAddonInfo("path")), "resources")
        except Exception:  # noqa: BLE001
            return None
    try:
        _, files = xbmcvfs.listdir(folder)
    except Exception:  # noqa: BLE001
        return None
    waves = sorted(f for f in files if f.lower().endswith(".wav"))
    for name in ["click.wav"] + waves:
        if name in waves:
            return os.path.join(folder, name)
    return None


def _debug_log(on):
    """Kodi's debug logging on (returns what it was) or back off."""
    from .common import jsonrpc, kodi_setting

    before = kodi_setting("debug.showloginfo")
    if before != on:
        jsonrpc("Settings.SetSettingValue", setting="debug.showloginfo", value=on)
    return before


def summary(found):
    """The findings in one short technical line (shown when nothing was heard)."""
    return "guisoundmode %s - guisoundvolume %s - passthrough %s - audio %s - soundskin %s - volume %s%s%s" % (
        found["gui_sounds"], found.get("gui_volume"), "on" if found["passthrough"] else "off",
        found["audio_codec"] or "-",
        found["sound_skin"] if found["sound_skin"] != "" else "none", found["volume"] or "-", " (muted)" if found["muted"] else "",
        " - paused" if found["paused"] else "")


# -- step 2: the voices (Azure / Google) --------------------------------------------------------------------------
SERVICE = "vo_service"  # "azure" / "google"
VOICE_SETTING = {"azure": "vo_voice_azure", "google": "vo_voice_google"}
RATE = "vo_rate"  # percent, 100 = normal
SPEEDUP = "vo_speedup"  # 0.4.0: long lines read faster to end before the next one
MAX_FAST = "vo_maxfast"  # 0.41.2 (user request): the most a long line is sped up, percent (110-200, 150)
CHAIN = "vo_chain"  # 0.5.1: lines that come while one is read wait for it instead of being skipped
VOICES = "vo_voices"  # 0.5.0 (hidden): {"azure": {"en": voice id, ...}, "google": {...}}, one voice per language
OTHER_LANGUAGES = 33581
LANGUAGES_HEADING = 33582
VOICE_FOLDER = "voiceover"

CHOOSE_HEADING = 33553
NO_KEY = 33563
NO_VOICE = 33564
SERVICE_FAILED = 33561
PLAYING = 33566


def _addon():
    """A new Addon object each time (VoiceOver 0.3.1, user report: voice-over on and nothing read): the service's
    long-lived one keeps the settings it read at its start and missed "Read the subtitles aloud" turned on."""
    import xbmcaddon

    return xbmcaddon.Addon(ADDON_ID)


def voice_settings():
    """The voice-over settings (read directly: they exist only in builds with the voice-over)."""
    from .common import _setting

    a = _addon()
    service = _setting(a, "String", SERVICE, "azure") or "azure"
    try:
        rate = int(_setting(a, "Int", RATE, 100) or 100) / 100.0
    except (TypeError, ValueError):
        rate = 1.0
    return {
        "service": service,
        "azure_key": _setting(a, "String", "vo_azure_key", ""),
        "azure_region": _setting(a, "String", "vo_azure_region", ""),
        "google_key": _setting(a, "String", "vo_google_key", ""),
        "voice": _setting(a, "String", VOICE_SETTING.get(service, "vo_voice_azure"), ""),
        "rate": min(2.0, max(0.5, rate)),
        "speedup": bool(_setting(a, "Bool", SPEEDUP, True)),
        "maxfast": _max_fast(a),
        "voices": _voices_of(_setting(a, "String", VOICES, ""), service),
        "chain": bool(_setting(a, "Bool", CHAIN, False)),
        "budget": budget_share(a) or NO_LIMIT,
    }


def _max_fast(addon):
    from .. import narration
    from .common import _setting

    try:
        percent = int(_setting(addon, "Int", MAX_FAST, 150) or 150)
    except (TypeError, ValueError):
        return narration.MAX_SPEEDUP
    return max(1.1, min(2.0, percent / 100.0))


def _voices_of(text, service=None):
    import json

    try:
        data = json.loads(text or "{}")
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    if service is None:
        return data
    voices = data.get(service)
    return voices if isinstance(voices, dict) else {}


def voice_for(config, language, service=None):
    """The voice of a language: the one chosen for it, else the best one of the service (0.5.0: one per language)."""
    from .. import tts

    lang = tts.base_language(language)
    voice = config.get("voice")
    if voice and tts.base_language(voice) == lang:
        return voice
    voice = (config.get("voices") or {}).get(lang)
    if voice and tts.base_language(voice) == lang:
        return voice
    return default_voice(service, language) if service is not None else None


def save_voice(config, language, voice, target=None):
    """Kept for its language; the voice of the target language is also the visible setting."""
    import json

    from .. import tts

    a = _addon()
    from .common import _setting

    data = _voices_of(_setting(a, "String", VOICES, ""))
    data.setdefault(config["service"], {})[tts.base_language(language)] = voice
    a.setSettingString(VOICES, json.dumps(data, sort_keys=True))
    if target is None or tts.base_language(language) == tts.base_language(target):
        a.setSettingString(VOICE_SETTING.get(config["service"], "vo_voice_azure"), voice)


def make_service(config, http=None):
    from .. import tts

    return tts.create(config["service"], config["azure_key"], config["azure_region"], config["google_key"],
                      http=http)


def _target():
    from .common import Settings

    return Settings().resolve_target()


def _missing_key(err):
    from .. import tts

    return isinstance(err, tts.TTSAuthError) and ("no key" in str(err) or "no region" in str(err))


def failure_kind(err):
    """Why the voice-over stopped, for the usage statistics: ``nokey`` (no key or region entered, 0.41.3: told apart
    from ``auth``, a key refused by the service), ``auth``, ``quota`` or ``error``."""
    from .. import tts

    if _missing_key(err):
        return "nokey"
    if isinstance(err, tts.TTSAuthError):
        return "auth"
    return "quota" if isinstance(err, tts.TTSQuotaError) else "error"


def _error_text(err):
    from .common import tr

    if _missing_key(err):
        return tr(NO_KEY)
    return tr(SERVICE_FAILED, str(err))


def choose_voice(http=None, language=None):
    """"Choose the voice": the voices of the target language at the chosen service, then "Other languages..."
    (0.5.0: one voice per language, for the original read aloud); the choice is saved for its language."""
    from .. import tts
    from .common import ADDON_NAME, lang_name, tr

    dialog = xbmcgui.Dialog()
    heading = "%s - %s" % (ADDON_NAME, tr(TAB))
    config = voice_settings()
    target = language or _target()
    try:
        every = make_service(config, http).voices()
    except tts.TTSError as err:
        _kodi_log("voices: %s" % err)
        dialog.ok(heading, _error_text(err))
        return None
    language = target
    while True:
        voices = tts.voices_for(every, language)
        ids = [v.id for v in voices]
        current_voice = voice_for(config, language)
        current = ids.index(current_voice) if current_voice in ids else -1
        labels = ["%s %s" % (v.label, tr(FREE_LABEL, _millions(tts.free_chars(config["service"], v.id))))
                  for v in voices]  # 0.3.3: the free allowance of each voice
        labels.append(tr(OTHER_LANGUAGES))
        index = dialog.select(tr(CHOOSE_HEADING, lang_name(language)), labels, preselect=current)
        if index < 0:
            return None
        if index < len(ids):
            break
        codes = sorted({tts.base_language(v.locale) for v in every if v.locale}, key=lambda c: lang_name(c))
        chosen = dialog.select(tr(LANGUAGES_HEADING), [lang_name(c) for c in codes])
        if chosen < 0:
            return None
        language = codes[chosen]
    save_voice(config, language, ids[index], target)
    _kodi_log("voice chosen: %s for %s (%s)" % (ids[index], tts.base_language(language), config["service"]))
    return ids[index]


def _millions(chars):
    value = chars / 1000000.0
    return ("%d M" % value) if value == int(value) else ("%.1f M" % value)


def default_voice(service, language):
    """The first voice of the language (preferred country), when none was chosen."""
    from .. import tts

    voices = tts.voices_for(service.voices(), language)
    return voices[0].id if voices else None


USAGE_FILE = "usage.json"
BUDGET_REACHED = 33573
FREE_LABEL = 33574
GATE = None  # one narration.RateGate for the whole service (every request to the voice services)


def _usage_path():
    from .common import PROFILE_DIR

    return os.path.join(PROFILE_DIR, VOICE_FOLDER, USAGE_FILE)


def _month(now=None):
    return time.strftime("%Y-%m", time.localtime(now))


def usage_read():
    import json

    try:
        with open(_usage_path(), encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (IOError, OSError, ValueError):
        return {}


_USAGE_LOCK = threading.Lock()


def usage_of(service, voice, now=None):
    """Characters sent this month for this family of voices (on this device)."""
    from .. import tts

    return int(usage_read().get(_month(now), {}).get("%s:%s" % (service, tts.voice_family(service, voice)), 0))


def usage_add(service, voice, chars, now=None):
    """VoiceOver 0.3.3 (user request): characters sent, per month and family of voices; the past months go."""
    import json

    from .. import tts

    with _USAGE_LOCK:
        data = usage_read()
        month = _month(now)
        data = {month: data.get(month, {})}
        key = "%s:%s" % (service, tts.voice_family(service, voice))
        data[month][key] = int(data[month].get(key, 0)) + int(chars)
        try:
            folder = os.path.dirname(_usage_path())
            if not os.path.isdir(folder):
                os.makedirs(folder)
            with open(_usage_path(), "w", encoding="utf-8") as handle:
                json.dump(data, handle)
        except (IOError, OSError) as err:
            log.info("Voice-over: usage not kept (%s)", err)
        return data[month][key]


BUDGET = "vo_budget"  # 2026-12-02 (user request): "Stop at (% of the free allowance)", 98 by default
QUOTA = "vo_quota"  # greyed line: free allowance of the kind of voice and the characters used this month
QUOTA_TEXT = 33657
QUOTA_CHOOSE = 33658


LIMIT = "vo_limit"  # 2026-12-02 (user request): off with a paid plan, never stopped by the add-on


def budget_share(addon=None):
    """Share of the free allowance the voice-over may use (setting "Stop at", 50 to 100 %); None when "Limit to the
    free allowance" is off (a paid plan: Azure S0, Google billing beyond the free characters)."""
    from .. import tts
    from .common import _setting

    addon = addon or _addon()
    if not _setting(addon, "Bool", LIMIT, True):
        return None
    try:
        percent = int(_setting(addon, "Int", BUDGET, 98) or 98)
    except (TypeError, ValueError):
        return tts.BUDGET_SHARE
    return max(0.5, min(1.0, percent / 100.0))


NO_LIMIT = "none"


def check_budget(service, voice, text, now=None, share=None):
    """Raises tts.TTSBudgetError when ``text`` would go over the share of the free monthly allowance of the voice
    set in "Stop at" (98 % by default). ``share`` None: read from the settings; ``NO_LIMIT``: not limited."""
    from .. import tts

    share = budget_share() if share is None else share
    if share is None or share == NO_LIMIT:  # "Limit to the free allowance" off: a paid plan
        return
    used = usage_of(service, voice, now)
    budget = tts.budget_chars(service, voice, share)
    if used + len(text) > budget:
        raise tts.TTSBudgetError(tts.voice_family(service, voice), used, budget, share)


def budget_text(err):
    from .. import tts
    from .common import tr

    return tr(BUDGET_REACHED, int(round(getattr(err, "share", tts.BUDGET_SHARE) * 100)), err.family.capitalize())


def _thousands(number):
    return "{:,}".format(int(number)).replace(",", " ")


def quota_text(config=None, now=None):
    """The greyed line "Free allowance of the voice" (2026-12-02, user request): the free characters a month of the
    kind of voice chosen and those sent this month on this device. The services tell nothing of it to a key (only
    their consoles do), so SubTranslate counts what it sends."""
    from .. import tts
    from .common import tr

    config = config or voice_settings()
    service, voice = config.get("service", "azure"), config.get("voice", "")
    family = tts.voice_family(service, voice)
    if family == "other":  # Google, no voice chosen yet: the allowance depends on its kind
        return tr(QUOTA_CHOOSE)
    free = tts.free_chars(service, voice)
    used = usage_of(service, voice, now)
    return tr(QUOTA_TEXT, family.capitalize(), _thousands(used), _thousands(free), int(used * 100 // free))


def refresh_quota(config=None, now=None):
    """Writes the greyed line when it changed (after a video, a voice chosen, the settings changed)."""
    try:
        text = quota_text(config, now)
        addon = _addon()
        if addon.getSettingString(QUOTA) != text:
            addon.setSettingString(QUOTA, text)
    except Exception:  # noqa: BLE001 - never the service
        log.exception("Voice-over: free allowance not shown")


def synthesize(service, config, text, voice, sleep=None, clock=None):
    """Every request to a voice service: within the monthly budget (0.3.3), at most 40 a minute (0.3.3), counted."""
    from .. import narration

    global GATE
    sleep = sleep or time.sleep
    clock = clock or time.time
    check_budget(config["service"], voice, text, share=config.get("budget"))
    if GATE is None:
        GATE = narration.RateGate()
    wait = GATE.wait(clock())
    if wait > 0:
        sleep(wait)
    GATE.note(clock())
    audio = service.synthesize(text, voice, config["rate"])
    usage_add(config["service"], voice, len(text))
    return audio


def speak(text, config=None, voice=None, http=None, name="line"):
    """Synthesizes ``text`` and plays it over the video. Returns the WAV path."""
    from .common import PROFILE_DIR

    config = config or voice_settings()
    service = make_service(config, http)
    voice = voice or config["voice"]
    audio = synthesize(service, config, text, voice)
    folder = os.path.join(PROFILE_DIR, VOICE_FOLDER)
    if not os.path.isdir(folder):
        os.makedirs(folder)
    # 0.5.2: always the same name: Kodi keeps every sound played by an add-on in memory under its file name until
    # the same name is played again (GUIAudioManager::PlayPythonSound, useCached False frees the previous one).
    path = os.path.join(folder, "%s.wav" % name)
    with open(path, "wb") as handle:
        handle.write(audio)
    xbmc.playSFX(path, False)
    return path


def clean_folder(keep=()):
    """Removes the old test files."""
    from .common import PROFILE_DIR

    folder = os.path.join(PROFILE_DIR, VOICE_FOLDER)
    if not os.path.isdir(folder):
        return
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        if path not in keep and name.startswith("test-"):
            try:
                os.remove(path)
            except OSError:
                pass


CONNECTION_OK = 33649


def test_connection(http=None):
    """"Test the connection" (0.41.2, user request): the key (and the Azure region) checked by asking the service for
    its voices. Returns the number of voices, or None."""
    from .. import tts
    from .common import ADDON_NAME, tr

    dialog = xbmcgui.Dialog()
    heading = "%s - %s" % (ADDON_NAME, tr(TAB))
    config = voice_settings()
    try:
        voices = make_service(config, http).voices()
    except tts.TTSError as err:
        _kodi_log("connection test: %s" % err)
        dialog.ok(heading, _error_text(err))
        return None
    _kodi_log("connection test: %s ok, %d voices" % (config["service"], len(voices)))
    dialog.ok(heading, tr(CONNECTION_OK, len(voices)))
    return len(voices)


def test_voice(http=None, language=None, sleep=None):
    """"Test the voice": a sentence in the target language, read by the chosen voice (or the first one).
    0.41.2 (user report: no sound with the passthrough on): Kodi's sound settings are set for the test as during a
    video, and put back after it (unless the voice-over keeps them)."""
    from .. import tts
    from .common import ADDON_NAME, lang_name, notify, tr

    sleep = sleep or time.sleep
    dialog = xbmcgui.Dialog()
    heading = "%s - %s" % (ADDON_NAME, tr(TAB))
    config = voice_settings()
    language = language or _target()
    started = time.time()
    sound = _test_sound_on(sleep)
    try:
        return _test_voice(dialog, heading, config, language, started, http, sound, sleep)
    finally:
        _test_sound_off(sound)


def _test_sound_on(sleep):
    """Kodi's sound settings for a test (as during a video): what was changed, to put it back."""
    if not adjust_wanted():
        return {}
    kept_before = os.path.exists(_adjust_path())
    changed = adjust_kodi_sound()
    passthrough = passthrough_off()
    if passthrough:
        sleep(1.5)  # Kodi opens its audio output again
    return {"gui": bool(changed) and not kept_before, "passthrough": passthrough}


def _test_sound_off(sound):
    if sound.get("gui"):
        restore_kodi_sound()
    if sound.get("passthrough") and not enabled():  # the voice-over on keeps the passthrough off
        passthrough_restore()


def _test_voice(dialog, heading, config, language, started, http, sound, sleep):
    from .. import narration, tts
    from .common import lang_name, notify, tr

    try:
        service = make_service(config, http)
        voice = voice_for(config, language, service)
        if not voice:
            dialog.ok(heading, tr(NO_VOICE, lang_name(language)))
            return None
        clean_folder()
        path = speak(tts.sample_text(language), config, voice, http, name="test")
    except tts.TTSBudgetError as err:
        _kodi_log("voice test: %s" % err)
        dialog.ok(heading, budget_text(err))
        return None
    except tts.TTSError as err:
        _kodi_log("voice test: %s" % err)
        dialog.ok(heading, _error_text(err))
        return None
    _kodi_log("voice test: %s, %s, rate %.2f, %.1f s, sound settings %s" % (
        config["service"], voice, config["rate"], time.time() - started, sound or "untouched"))
    notify(tr(PLAYING, voice), time_ms=4000)
    if sound.get("gui") or sound.get("passthrough"):  # heard before the settings are put back
        try:
            with open(path, "rb") as handle:
                sleep(narration.wav_duration_ms(handle.read()) / 1000.0 + 0.5)
        except (IOError, OSError):
            sleep(4.0)
    return path


# -- step 3: lines prepared ahead in the background, cache, basic playback ----------------------------------------
ENABLED = "vo_enabled"
AHEAD = "vo_ahead"  # minutes of lines prepared ahead of the position
CACHE_FOLDER = "cache"
CACHE_MAX_BYTES = 300 * 1024 * 1024  # used when no size is given
CACHE_SETTING = "vo_cache_mb"  # 0.5.3: size of the cache, 20-500 MB (100)
CACHE_DAYS = 30  # 0.5.3: lines unused for this many days are removed whatever the size
CACHE_CLEARED = 33589
STARTED = 33571
STOPPED = 33572
PLAY_EVERY = 0.1  # seconds between two looks at the position (playback)
PREPARE_PAUSE = 0.3  # seconds between two lines synthesized when they are needed soon (URGENT_MS)
AHEAD_PAUSE = 2.0  # 0.3.2: seconds between two lines synthesized further ahead (about 30 a minute at most)
RATE_LIMIT_WAIT = (15, 30, 60, 120)  # 0.3.2: seconds of pause after an HTTP 429, longer each time in a row
UNREACHABLE_WAIT = 30  # seconds before trying again after a network failure


def enabled():
    from .. import features
    from .common import _setting

    return bool(features.SPOKEN and _setting(_addon(), "Bool", ENABLED, False))


def ahead_ms():
    from .common import _setting

    try:
        minutes = int(_setting(_addon(), "Int", AHEAD, 3) or 3)
    except (TypeError, ValueError):
        minutes = 3
    return max(1, min(15, minutes)) * 60000


def cache_dir():
    from .common import PROFILE_DIR

    folder = os.path.join(PROFILE_DIR, VOICE_FOLDER, CACHE_FOLDER)
    if not os.path.isdir(folder):
        os.makedirs(folder)
    return folder


def cache_limit_bytes():
    from .common import _setting

    try:
        mb = int(_setting(_addon(), "Int", CACHE_SETTING, 100) or 100)
    except (TypeError, ValueError):
        mb = 100
    return max(20, min(500, mb)) * 1024 * 1024


def prune_cache(folder=None, max_bytes=None, now=None, days=CACHE_DAYS):
    """0.5.3: the lines unused for ``days`` days go; then the oldest ones while the cache is over its size (the
    setting, 100 MB by default). A line read again counts as used (its date is renewed). Returns the files removed."""
    folder = folder or cache_dir()
    max_bytes = cache_limit_bytes() if max_bytes is None else max_bytes
    now = time.time() if now is None else now
    files = []
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        try:
            stat = os.stat(path)
        except OSError:
            continue
        files.append((stat.st_mtime, stat.st_size, path))
    total = sum(size for _, size, _ in files)
    removed = 0
    for mtime, size, path in sorted(files):
        if total <= max_bytes and now - mtime < days * 86400:
            break
        try:
            os.remove(path)
            total -= size
            removed += 1
        except OSError:
            pass
    return removed


def clear_cache():
    """"Clear the voice-over cache" (0.5.3): every line kept goes. Returns the bytes freed."""
    folder = cache_dir()
    freed = 0
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        try:
            size = os.path.getsize(path)
            os.remove(path)
            freed += size
        except OSError:
            pass
    _kodi_log("cache cleared: %d bytes" % freed)
    return freed


SLOTS = 3  # 0.5.2: the lines are played under 3 file names in turn: Kodi keeps 3 sounds in memory, not every line
KEEP_BEHIND_MS = 30000  # 0.5.2: lines read more than this long ago are forgotten (read again from the disk cache)
FORGET_EVERY = 10.0  # seconds between two clean-ups of the lines prepared


def play_in_slot(path, slot, folder=None):
    """Plays a line of the cache under the file name of its slot (see SLOTS). Returns the slot file."""
    import shutil

    from .common import PROFILE_DIR

    folder = folder or os.path.join(PROFILE_DIR, VOICE_FOLDER)
    target = os.path.join(folder, "slot-%d.wav" % slot)
    shutil.copyfile(path, target)
    xbmc.playSFX(target, False)
    return target


def _stop_sfx():
    try:
        xbmc.stopSFX()
    except Exception:  # noqa: BLE001 - older Kodi
        pass


class Narrator(object):
    """Reads the lines of one video aloud: a thread prepares (synthesizes) the lines ahead of the position, another
    plays each one when its time comes. The service gives the lines (``set_lines``) and stops it."""

    def __init__(self, video, language, position, paused, config=None, http=None, ahead=None, sleep=None,
                 play=None, stop_sound=None):
        from .. import narration

        self.video = video
        self.language = language
        self.position = position  # () -> ms
        self.paused = paused  # () -> bool
        self.config = config or voice_settings()
        self.http = http
        self.ahead = ahead or ahead_ms()
        self.sleep = sleep or time.sleep
        self.play = play or self._play_in_slot
        self.slot = 0
        self.forgotten_at = 0.0
        self.stop_sound = stop_sound or _stop_sfx
        self.pace = narration.Pace()
        self.busy_until = 0  # 0.4.0: position (ms) where the line being heard ends
        self.was_paused = False
        self.lines = []
        self.lock = threading.Lock()
        self.ready = {}  # text -> (wav path, duration ms)
        self.played = set()
        self.stopped = False
        self.failure = None
        self.failure_kind = None
        self.voice = None
        self.stats = {"synthesized": 0, "cached": 0, "played": 0, "late": 0, "not_ready": 0, "seconds": 0.0,
                      "faster": 0, "overlap": 0}
        self.threads = []

    def set_lines(self, lines):
        with self.lock:
            self.lines = list(lines)

    def _lines(self):
        with self.lock:
            return self.lines

    def start(self):
        prune_cache()
        for target, name in ((self._prepare_loop, "prepare"), (self._play_loop, "play")):
            thread = threading.Thread(target=target, name="SubTranslate voice-over %s" % name)
            thread.daemon = True
            thread.start()
            self.threads.append(thread)
        return self

    def stop(self):
        if not self.stopped:
            self.stopped = True
            _kodi_log("narrator stopped: %s" % self.summary())

    def summary(self):
        return "voice %s, %s" % (self.voice, ", ".join("%s %s" % (k, round(v, 1) if isinstance(v, float) else v)
                                                       for k, v in sorted(self.stats.items())))

    # preparing -------------------------------------------------------------------------------------------------
    def _choose_voice(self, service):
        return voice_for(self.config, self.language, service)

    def prepare_once(self, service, folder):
        """Synthesizes the next line to prepare. Returns None when there is nothing to do now, else the pause to
        make before the next one (short for a line needed soon, longer further ahead: 0.3.2)."""
        from .. import narration

        position = self.position()
        todo = narration.to_prepare(self._lines(), position, self.ahead, self.ready)
        if not todo:
            return None
        line = todo[0]
        lines = self._lines()
        base = self.config["rate"]
        factor = 1.0
        if self.config.get("speedup", True):  # 0.4.0: a long line read faster to end before the next one
            slot = narration.slot_ms(lines, narration.index_of(lines, line))
            factor = narration.speedup(len(line.text), slot, self.pace, base,
                                       self.config.get("maxfast", narration.MAX_SPEEDUP))
        path, rate = self._cached(folder, line.text, base, factor)
        if path is not None:
            self.stats["cached"] += 1
            try:
                os.utime(path, None)  # recently used: kept by prune_cache
            except OSError:
                pass
            with open(path, "rb") as handle:
                audio = handle.read()
        else:
            rate = min(2.0, round(base * factor, 2))
            path = os.path.join(folder, narration.cache_name(self.config["service"], self.voice, rate, line.text))
            started = time.time()
            audio = synthesize(service, dict(self.config, rate=rate), line.text, self.voice, sleep=self.sleep)
            self.stats["seconds"] += time.time() - started
            self.stats["synthesized"] += 1
            self.stats["chars"] = self.stats.get("chars", 0) + len(line.text)
            temp = path + ".part"
            with open(temp, "wb") as handle:
                handle.write(audio)
            os.replace(temp, path)
        if factor > 1.0:
            self.stats["faster"] += 1
        duration = narration.wav_duration_ms(audio)
        self.pace.learn(len(line.text), duration, rate)
        self.ready[line.text] = (path, duration)
        if len(todo) > 1 and todo[1].start - position <= narration.URGENT_MS:
            return PREPARE_PAUSE
        return AHEAD_PAUSE

    def _cached(self, folder, text, base, factor):
        """A version of the line already synthesized at the speed needed or faster (up to the maximum)."""
        from .. import narration

        step = factor
        while step <= self.config.get("maxfast", narration.MAX_SPEEDUP) + 1e-9:
            rate = min(2.0, round(base * step, 2))
            path = os.path.join(folder, narration.cache_name(self.config["service"], self.voice, rate, text))
            if os.path.isfile(path):
                return path, rate
            step = round(step + narration.SPEEDUP_STEP, 2)
        return None, None

    def _prepare_loop(self):
        from .. import tts
        from .common import notify, tr

        try:
            service = make_service(self.config, self.http)
            self.voice = self._choose_voice(service)
            if not self.voice:
                raise tts.TTSError("no voice for %s" % self.language)
            _kodi_log("narrator started: %s, %s, voice %s, %d min ahead" % (
                os.path.basename(self.video), self.config["service"], self.voice, self.ahead // 60000))
            notify(tr(STARTED, self.voice), time_ms=4000, in_box=True)
            folder = cache_dir()
            limited = 0
            while not self.stopped:
                try:
                    pause = self.prepare_once(service, folder)
                except tts.TTSUnreachable as err:
                    _kodi_log("narrator: %s, trying again in %d s" % (err, UNREACHABLE_WAIT))
                    self._wait(UNREACHABLE_WAIT)
                    continue
                except tts.TTSRateLimit as err:  # 0.3.2: slowed down, never stopped for this
                    wait = err.retry_after or RATE_LIMIT_WAIT[min(limited, len(RATE_LIMIT_WAIT) - 1)]
                    limited += 1
                    self.stats["limited"] = self.stats.get("limited", 0) + 1
                    _kodi_log("narrator: %s, waiting %d s" % (err, wait))
                    self._wait(wait)
                    continue
                limited = 0 if pause is not None else limited
                if time.time() - self.forgotten_at >= FORGET_EVERY:
                    self.forget()
                self._wait(pause if pause is not None else 1.0)
        except tts.TTSBudgetError as err:  # 0.3.3: the share set of the free allowance used (98 % by default)
            self.failure, self.failure_kind = str(err), "budget"
            _kodi_log("narrator: %s" % err)
            notify(budget_text(err), time_ms=10000, in_box=True)
            self.stop()
        except tts.TTSError as err:  # key, quota...: stopped, said once
            self.failure = str(err)
            self.failure_kind = failure_kind(err)
            _kodi_log("narrator: %s" % err)
            notify(tr(STOPPED, str(err)), time_ms=8000, in_box=True)
            self.stop()
        except Exception as err:  # noqa: BLE001 - never the service
            self.failure, self.failure_kind = str(err), "crash"
            log.exception("Voice-over: preparing failed")
            self.stop()

    def _wait(self, seconds):
        end = time.time() + seconds
        while not self.stopped and time.time() < end:
            self.sleep(min(0.2, seconds))

    # playing ---------------------------------------------------------------------------------------------------
    def play_once(self, last_position=None):
        """Plays the line due now, if ready. Returns the position seen.

        0.4.0 (step 4): a pause or a seek stops the line being heard; a line due while the previous one ends within
        ``WAIT_BUSY_MS`` waits for it, later it is skipped (never two voices at once)."""
        from .. import narration

        position = self.position()
        if (last_position is not None and 0 < position - last_position <= 4000 and self.stats["played"]
                and not self.failure_kind):  # 0.41.4: time of video with a working voice-over (after a first line)
            self.stats["active_ms"] = self.stats.get("active_ms", 0) + position - last_position
        if last_position is not None and (position < last_position - 1500 or position > last_position + 4000):
            self.played = narration.after_jump(self.played, position)  # a seek
            self._silence()
        if self.paused():
            if not self.was_paused:
                self._silence()
            self.was_paused = True
            return position
        self.was_paused = False
        chain = self.config.get("chain", False)  # 0.5.1: lines wait for the one being read instead of being skipped
        late_ms = narration.CHAIN_LAG_MS if chain else narration.LATE_MS
        line, skipped = narration.due(self._lines(), position, self.played, late_ms=late_ms)
        self.stats["late"] += len(skipped)
        if line is None:
            return position
        ready = self.ready.get(line.text)
        if not ready:
            if position - line.start > (narration.CHAIN_LAG_MS if chain else narration.LATE_MS // 2):  # given up
                self.played.add(line.start)
                self.stats["not_ready"] += 1
            return position
        busy = self.busy_until - position
        if busy > 0:
            if chain:
                if busy <= narration.CHAIN_LAG_MS - (position - line.start):
                    return position  # read right after the one being heard
            elif busy <= narration.WAIT_BUSY_MS and position - line.start <= narration.LATE_MS:
                return position  # the previous line is ending: this one waits a little
            self.played.add(line.start)  # it would be heard over the previous one
            self.stats["overlap"] += 1
            return position
        path, duration = ready
        self.play(path)
        self.played.add(line.start)
        self.busy_until = position + duration
        self.stats["played"] += 1
        return position

    def _play_in_slot(self, path):
        play_in_slot(path, self.slot)
        self.slot = (self.slot + 1) % SLOTS

    def forget(self, position=None, now=None):
        """0.5.2 (user report: freezes after a few minutes): only the lines from KEEP_BEHIND_MS before the position
        to the window ahead are kept in memory; a seek back finds the others again in the disk cache."""
        from .. import narration

        position = self.position() if position is None else position
        keep = {line.text for line in self._lines()
                if position - KEEP_BEHIND_MS <= line.start <= position + self.ahead + narration.EARLY_MS}
        for text in [t for t in self.ready if t not in keep]:
            del self.ready[text]
        self.forgotten_at = time.time() if now is None else now

    def _silence(self):
        if self.busy_until:
            self.stop_sound()
        self.busy_until = 0

    def _play_loop(self):
        last = None
        try:
            while not self.stopped:
                last = self.play_once(last)
                self.sleep(PLAY_EVERY)
        except Exception:  # noqa: BLE001
            log.exception("Voice-over: playback failed")
            self.stop()


# -- 0.5.4: Kodi's sound settings adjusted while the voice-over plays, then put back --------------------------------
ADJUST = "vo_adjust"  # on by default
ADJUST_FILE = "kodi-sound.json"  # {setting: [original, applied]}: put back at the end, or at the next start of Kodi
ADJUSTED = 33593
KODI_DEFAULT_SOUNDS = "resource.uisounds.kodi"


def adjust_wanted():
    from .common import _setting

    return bool(_setting(_addon(), "Bool", ADJUST, True))


def _adjust_path():
    from .common import PROFILE_DIR

    return os.path.join(PROFILE_DIR, VOICE_FOLDER, ADJUST_FILE)


def _wanted_values(current):
    """What Kodi needs to play an add-on's sound over a video (see sound_test): interface sounds always, a set of
    navigation sounds (none: Kodi plays no interface sound at all), full volume of interface sounds, no passthrough."""
    wanted = {GUI_SOUNDS: GUI_ALWAYS, GUI_VOLUME: 100}  # 0.6.2: the passthrough follows the setting (passthrough_off)
    if current.get(SOUND_SKIN) == "":
        wanted[SOUND_SKIN] = KODI_DEFAULT_SOUNDS
    return wanted


def adjust_kodi_sound():
    """Changes the settings that stop the voice from being heard, keeping their values to put them back.
    Returns the settings changed."""
    import json

    from .common import jsonrpc, kodi_setting

    path = _adjust_path()
    try:
        with open(path, encoding="utf-8") as handle:
            saved = json.load(handle)
    except (IOError, OSError, ValueError):
        saved = {}
    current = {key: kodi_setting(key) for key in (GUI_SOUNDS, GUI_VOLUME, PASSTHROUGH, SOUND_SKIN)}
    changed = []
    for key, value in _wanted_values(current).items():
        if current.get(key) is None or current.get(key) == value:
            continue
        result = jsonrpc("Settings.SetSettingValue", setting=key, value=value)
        if result is True:
            if key not in saved:  # the value of the user, not one set by us before
                saved[key] = [current[key], value]
            changed.append(key)
    if saved:
        try:
            folder = os.path.dirname(path)
            if not os.path.isdir(folder):
                os.makedirs(folder)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(saved, handle)
        except (IOError, OSError) as err:
            log.info("Voice-over: Kodi's sound settings not kept (%s)", err)
    if changed:
        _kodi_log("Kodi's sound settings adjusted: %s" % ", ".join(
            "%s %r -> %r" % (k, current[k], saved[k][1]) for k in changed))
    return changed


def restore_kodi_sound():
    """Puts back the values kept by adjust_kodi_sound (a setting the user changed since is left as it is)."""
    import json

    from .common import jsonrpc, kodi_setting

    path = _adjust_path()
    try:
        with open(path, encoding="utf-8") as handle:
            saved = json.load(handle)
    except (IOError, OSError, ValueError):
        return []
    restored = []
    for key, (original, applied) in saved.items():
        if kodi_setting(key) == applied and jsonrpc("Settings.SetSettingValue", setting=key, value=original) is True:
            restored.append(key)
    try:
        os.remove(path)
    except OSError:
        pass
    if restored:
        _kodi_log("Kodi's sound settings put back: %s" % ", ".join(restored))
    return restored


BLOCKED = 33598


def blockers(found=None):
    """0.6.0: Kodi's settings that stop the voice from being heard over a video (when they are not adjusted)."""
    found = found or state()
    names = []
    if found.get("gui_sounds") != GUI_ALWAYS:
        names.append(GUI_SOUNDS)
    if found.get("sound_skin") == "":
        names.append(SOUND_SKIN)
    try:
        if int(found.get("gui_volume")) == 0:
            names.append(GUI_VOLUME)
    except (TypeError, ValueError):
        pass
    if found.get("passthrough") and found.get("bitstream"):
        names.append(PASSTHROUGH)
    return names



# -- 0.6.2 (user decision): the passthrough is off as long as "Read the subtitles aloud" is on ----------------------
# Changing it during playback makes Kodi open the video again; on the Fire TV the subtitles were then shown at the top
# of the picture until Kodi was restarted. It is now turned off when the voice-over is turned on, and put back when
# the voice-over is turned off, never during a video.
PASS_FILE = "passthrough.json"


def _pass_path():
    from .common import PROFILE_DIR

    return os.path.join(PROFILE_DIR, VOICE_FOLDER, PASS_FILE)


def passthrough_off():
    """Turns the passthrough off (kept to be put back). Returns True when it was changed now."""
    from .common import jsonrpc, kodi_setting

    if kodi_setting(PASSTHROUGH) is not True:
        return False
    if jsonrpc("Settings.SetSettingValue", setting=PASSTHROUGH, value=False) is not True:
        return False
    path = _pass_path()
    if not os.path.exists(path):
        try:
            folder = os.path.dirname(path)
            if not os.path.isdir(folder):
                os.makedirs(folder)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write('{"original": true}')
        except (IOError, OSError) as err:
            log.info("Voice-over: passthrough not kept (%s)", err)
    _kodi_log("passthrough turned off (voice-over on)")
    return True


def passthrough_restore():
    """Puts the passthrough back when the voice-over turned it off (not if the user turned it on again meanwhile)."""
    from .common import jsonrpc, kodi_setting

    path = _pass_path()
    if not os.path.exists(path):
        return False
    restored = False
    if kodi_setting(PASSTHROUGH) is False:
        restored = jsonrpc("Settings.SetSettingValue", setting=PASSTHROUGH, value=True) is True
    try:
        os.remove(path)
    except OSError:
        pass
    if restored:
        _kodi_log("passthrough put back (voice-over off)")
    return restored



COUNTS = ("voplay", "vosyn", "vocache", "vochars", "vofast", "volate", "vonr", "voover", "volim", "vowatch")


def usage_fields(narrator):
    """What the voice-over did for a video, for the usage statistics (2026-12-01, user request: a dashboard of the
    voice-over). Codes and counts only."""
    from .. import tts

    stats = narrator.stats
    fields = {
        "vo": narrator.config.get("service", ""),
        "vofam": tts.voice_family(narrator.config.get("service", ""), narrator.voice or ""),
        "volang": tts.base_language(narrator.language or ""),
        "voplay": str(stats.get("played", 0)), "vosyn": str(stats.get("synthesized", 0)),
        "vocache": str(stats.get("cached", 0)), "vochars": str(stats.get("chars", 0)),
        "vofast": str(stats.get("faster", 0)), "volate": str(stats.get("late", 0)),
        "vonr": str(stats.get("not_ready", 0)), "voover": str(stats.get("overlap", 0)),
        "volim": str(stats.get("limited", 0)),
        # 0.41.4 (user request): minutes of video with the voice-over really working, counted from its first line
        # read; 0 when it never read one (a key missing or refused)
        "vowatch": str(int(round(stats.get("active_ms", 0) / 60000.0)) if stats.get("played") else 0),
        "vochain": bool(narrator.config.get("chain")),
    }
    # 2026-12-02 (user request: the voice and the settings in the voice-over dashboard): the voice's technical
    # name (a code of the service, e.g. pl-PL-MarekNeural), the speed and the maximum speed-up (%, 0 when long
    # lines are not sped up), the free quota usage threshold (%, 0 when not limited)
    config = narrator.config
    if narrator.voice:
        fields["vovoice"] = narrator.voice
    try:
        fields["vorate"] = str(int(round(float(config.get("rate", 1.0)) * 100)))
        maxfast = int(round(float(config.get("maxfast", 1.5)) * 100))
        fields["vomaxf"] = str(maxfast) if config.get("speedup", True) else "0"
        budget = config.get("budget")
        if budget == NO_LIMIT:
            fields["vothr"] = "0"
        elif budget:
            fields["vothr"] = str(int(round(float(budget) * 100)))
    except (TypeError, ValueError):
        pass
    if narrator.failure_kind:
        fields["voerr"] = narrator.failure_kind
    return fields
