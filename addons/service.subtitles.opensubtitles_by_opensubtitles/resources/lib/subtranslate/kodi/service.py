# -*- coding: utf-8 -*-
"""Background service: progressive translation and automatic mode.

The subtitle dialog (subtitle_module) asks this service to translate a file
(``Other.translate`` notification) and follows its progress through a
property of the home window. The service:

1. translates the part being watched first, then the rest of the file;
2. writes a partial file once the first minutes are translated (cues not yet
   translated keep their original text): the dialog can return it to Kodi so
   that playback continues with subtitles;
3. keeps translating, reloads the subtitle when the viewer reaches (or seeks
   to) a part that has just been translated, and loads the final file at the
   end; copies of the partial file stored by Kodi are replaced by the final one.

Automatic mode (optional): translate when playback starts, or when another
add-on downloads a subtitle in another language during playback.
"""
import hashlib
import json
import logging
import os
import re
import threading
import time

import xbmc
import xbmcgui
import xbmcvfs

from .. import encoding, filenames, languages, matching, pipeline
from ..cache import text_hash
from . import ADDON_ID, engine_health, finder, online, progress
from .common import (
    ADDON_NAME,
    jsonrpc,
    SERVICE_PROPERTY,
    OWNER_PROPERTY,
    Settings,
    basename,
    dirname,
    PROFILE_DIR,
    ensure_dir,
    error_message,
    home_window,
    join,
    add_history,
    add_usage,
    audio_language,
    heard_language,
    current_audio,
    current_subtitle_index,
    current_subtitle,
    player_alone,
    current_subtitle_name,
    shown_file,
    cards_signature,
    display_signature,
    last_output,
    new_output_folder,
    remember_output,
    write_both_outputs,
    finished_message,
    kodi_setting,
    lang_name,
    notify,
    read_bytes,
    read_text,
    set_status,
    setup_logging,
    tr,
    write_text,
    log_memory,
)

log = logging.getLogger("subtranslate")

TEMP_DIR = "special://temp/subtranslate/"
RELOAD_INTERVAL = 20  # seconds between two reloads of a partial subtitle
RELOAD_AHEAD_MS = 60000  # newly translated parts this close to the position trigger a reload
ALTERNATE_DELAY = 3  # seconds for Kodi to load the returned file before adding the other version
AUTO_PLAY_DELAY = 3  # seconds after playback start before looking for subtitles
AUTO_TRIES = 3  # automatic mode: downloads tried in each group before giving up
AUTO_EMBEDDED_DEADLINE = 20  # seconds for the first part of an embedded track
RESULTS_CHECK_DELAY = 1.5  # seconds after a search before checking Kodi shows its results (0.33.0)
ALTERNATE_DELAY = 2  # seconds after the final file before adding the other version (0.33.0)
NAMED_TIMEOUT = 8  # seconds to wait for Kodi's own copy before adding SubTranslate's named one
SEARCH_AGAIN_DELAY = 1.0  # seconds after a switch of the results before its search is run again (0.39.0~beta2)
EAR_TEXT_MAX = 70  # 0.39.2~beta11: characters of the line shown in the one-line box
EAR_AHEAD_MS = 2000  # 0.39.2~beta21: the line proposed, from this far after the position...
EAR_WITHIN_MS = 180000  # ... to this far (beyond, or once passed, another one is proposed)
EAR_BOX_SECONDS = 3600  # 0.39.2~beta18: the box waiting for a line is given up by the position, not the clock
RESUME_DELAY = 6  # 0.39.2~beta17: seconds after a video starts before its unfinished work goes on
RESUME_HOURS = 24  # unfinished translations older than this are not continued
AUDIO_CHANGE_DELAY = 3.0  # 0.39.2~beta5: seconds after the last audio track change
PRESEARCH_DELAY = 4  # seconds after playback start before the prepared search (the stream settles first)
EARLY_AHEAD_MS = 10 * 60 * 1000  # Context Cards shown early (beta12): 10 minutes ahead are ready...
EARLY_CARDS = 5  # ... or 5 cards ahead of the position
EARLY_EVERY = 90  # seconds between two early reloads




class ActiveJob(object):
    def __init__(self, job_id, job, src, video, target, mode, auto, path, origin=None):
        self.id = job_id
        self.base = None
        self.origin = origin or basename(src or "")
        self.job = job
        self.src = src
        self.video = video
        self.target = target
        self.mode = mode  # "progressive" or "wait"
        self.auto = auto  # started by the service itself
        self.path = path
        self.attached = False  # a partial file is loaded in Kodi
        self.partial_ready = False
        self.partial_hashes = set()
        self.loaded_batches = set()
        self.last_reload = 0.0
        self.finished = False
        self.cancelled = False
        self.translator = None
        self.rest_state = None  # embedded track: "running" while the rest of it is read, then "done"/"failed"
        self.activity = {}  # what the translator is doing (progress.activity), shown in the progress window
        self.full_text = None  # the whole embedded track, once read (swapped in by the main loop)
        self.source_text = None  # 0.39.2~beta17: kept to continue the translation at the next viewing
        self.release = ""


class _Player(xbmc.Player):
    def __init__(self, service):
        xbmc.Player.__init__(self)
        self.service = service

    def _active(self):
        superseded = getattr(self.service, "superseded", None)
        return not (superseded and superseded())

    def onAVStarted(self):
        if self._active():
            self.service.on_playback_started()

    def onPlayBackStopped(self):
        self.service.note_stopped()

    def onPlayBackEnded(self):
        self.service.note_stopped(ended=True)

    def onPlayBackPaused(self):
        if self._active():
            self.service.on_paused()

    def onAVChange(self):
        if self._active():
            self.service.on_av_change()

    def onPlayBackResumed(self):
        self.service.on_resumed()



# 2026-12-10: the automatic mode is not run for these (no subtitle site has their videos)
AUTO_SKIP_PATHS = ("googlevideo.com", "youtube", "plugin.video.tubed", "plugin.video.invidious")
CLOSE_VERSION = 33803  # "Subtitle of another version (%s): out of sync? Other actions > Synchronise by ear"
CLOSE_SYNCED_TRACK, CLOSE_SYNCED_LANG = 33805, 33806  # another version put in sync on a track / another language
CLOSE_SYNCED_TRACK_TRANSLATED, CLOSE_SYNCED_LANG_TRANSLATED = 33807, 33808  # ... then translated
LOOSE_SCORE = 0.7  # 2026-12-16: another version of another source: its lines must match this share of the reference
CLOSE_SYNC_TRIES = 2  # subtitles of the video's own version downloaded at most as a timing reference
QUOTA_PROVIDERS = ("opensubtitles",)  # few downloads a day without an account: used last as a reference
CLOSE_VERSION_TRANSLATED = 33804  # "%s subtitle of another version (%s), translated into %s. Out of sync? ..."
STOP_SETTLE_S = 1  # 2026-12-08: seconds without playing before the end of a video is handled
STOP_MAX_S = 10  # ... or at most this long after Kodi said the video stops
_suitable = online.suitable  # 0.40.8~beta1: shared with the "Best match" of the results window

class Service(xbmc.Monitor):
    def __init__(self):
        xbmc.Monitor.__init__(self)
        from . import common

        common.IN_SERVICE = True  # the message box is shown by the service only (beta11)
        self.settings = Settings()
        setup_logging(self.settings.debug)
        self.player = _Player(self)
        self.current = None
        self.play_started = None
        self.auto_play_at = None
        self.presearch_at = None
        self.pending_alternate = None  # (when, video, path) of the other version to add
        self.learn_track = None  # (video, track number) whose cards were started in learning mode (beta18)
        self.search_again_at = None  # 0.39.0~beta2: the subtitle window's search, run again at this time
        self.pending_named = None  # SubTranslate's well-named copy to add after Kodi's own copy
        self.cards_worker = None  # Context Cards being made in the background (0.37.0)
        self.cards_progress = None  # how they are coming (0.37.0~beta3)
        self.shown_cards = None  # (video, cards) of the subtitle shown, for the pause panel (0.37.0~beta5)
        self.shown_cards_key = None  # 0.40.1~beta2: the subtitle those cards belong to (names / file read as is)
        self.cards_applied = None  # the worker whose cards are in the subtitle shown (0.39.2~beta1: restyled)
        self.ear = None  # 0.39.2~beta8: synchronised by ear: {"video", "key", "base", "points"}
        from . import stats

        self.usage = stats.VideoUsage()  # 0.40.5~beta4: what SubTranslate did for the video, sent at the end
        self.cards_failed_for = None  # 0.40.7~beta4: the video whose automatic cards failed was told once
        self.pending_pair = None  # 0.40.9~beta1: (video, path or None) of a pair made from the tracks of a stream
        self.ear_start_at = None  # beta10: asked from the results: started once their window is closed
        self.resume_at = None  # 0.39.2~beta17: unfinished work of the video continued a moment after it starts
        self.cards_resume = None  # the video whose cards stopped with it
        self.cards_heard = None  # 0.39.2~beta5: the language heard when the cards of the subtitle shown were decided
        self.last_audio = None  # (index, language) of the audio track played
        self.audio_changed_at = None  # the cards follow a new audio track at this time
        self.pause_panel = None
        self.last_as_is = None  # last subtitle loaded as is: {"video", "src", "lang", "target", "origin"}
        self.narrator = None  # feature/lektor: the voice-over of the video playing (voiceover.Narrator)
        self.voice_adjusted = None  # 0.5.5: the video for which Kodi's sound settings were changed
        self.voice_reattach = None  # 0.5.5: (subtitle, time) to load again when Kodi opens the video again
        self.voice_checked_at = 0.0
        self.last_choice = None  # 0.39.2~beta19: "as_is" or "translation", the last one chosen for the video
        self.stop_due = None  # 2026-12-08: (time, ended) when Kodi said the video stops, until the player has closed
        self.stop_closed_at = None
        # 0.37.0~beta19 (user's log: every card made twice, every key given back twice): two instances of the
        # service ran together, most likely the old one left running when Kodi updated the add-on. The last
        # one started is in charge; an older one sees it and stops.
        self.instance = "%d-%.6f" % (os.getpid(), time.time())
        try:
            from .toast import TOAST

            TOAST.can_show = player_alone  # 0.40.1~beta1
            TOAST.home_thread = threading.current_thread()  # 0.40.4~beta8
            TOAST.hold = lambda: bool(self.ear and self.ear.get("phase"))  # 0.40.4~beta9: the sync by ear first
        except Exception:
            log.exception("Message box")
        home_window().setProperty(OWNER_PROPERTY, self.instance)
        home_window().setProperty(SERVICE_PROPERTY, "ready")

    def superseded(self):
        owner = home_window().getProperty(OWNER_PROPERTY)
        return bool(owner) and owner != self.instance

    # -- Kodi callbacks --------------------------------------------------------
    def onSettingsChanged(self):
        before = display_signature(self.settings)
        cards_before = cards_signature(self.settings)
        old = self.settings
        self.settings = Settings()
        self._note_changes(old, self.settings)
        if bool(getattr(old, "usage_stats", True)) != bool(getattr(self.settings, "usage_stats", True)):
            from . import stats  # 0.40.7~beta2 (user request): one message when turned off or on again

            stats.send_choice(bool(getattr(self.settings, "usage_stats", True)))
        setup_logging(self.settings.debug)
        online.clear_cache()  # new keys, sources or languages: the next search starts afresh
        self._voice_quota()
        if display_signature(self.settings) != before:
            self.refresh_display(line_length_changed=before[3:5] != display_signature(self.settings)[3:5])
        elif cards_signature(self.settings) != cards_before:
            self.restyle_cards()

    def onNotification(self, sender, method, data):
        if sender != ADDON_ID or self.superseded():
            return
        try:
            payload = json.loads(data) if data else {}
            if isinstance(payload, str):  # some Kodi versions double-encode
                payload = json.loads(payload)
        except ValueError:
            payload = {}
        current = self.current
        if method.endswith(".translate"):
            self.start(payload)
        elif method.endswith(".cancel") and current and current.id == payload.get("id"):
            current.cancelled = True
            self._publish(current, "cancelled")
            self.current = None
        elif method.endswith(".display"):
            self.change_display()
        elif method.endswith(".named"):
            self.pending_named = dict(payload, before=self._stream_count(), until=time.time() + NAMED_TIMEOUT)
        elif method.endswith(".subtitle_chosen"):  # 0.39.2~beta18: another subtitle chosen in the results
            self.ear_reset("another subtitle chosen")
            self.last_choice = None
            self._forget_cards("another subtitle chosen")
        elif method.endswith(".as_is_loaded"):  # 0.39.2~beta19: read as is without the cards
            self.last_as_is, self.last_choice = payload, "as_is"
        elif method.endswith(".cards_as_is"):
            self.last_as_is, self.last_choice = payload, "as_is"  # for "Make the cards now", sync by ear
            self.start_cards_as_is(payload, only_cached=not self.settings.cards_auto)
        elif method.endswith(".message"):  # from the subtitle window's script (beta11): shown in the box
            from .toast import TOAST

            # 0.40.2~beta1: the box now, or when it can be shown (never Kodi's notification during playback)
            text, seconds = payload.get("text") or "", float(payload.get("seconds") or 6)
            if not (player_alone() and TOAST.say(text, seconds)) and not payload.get("transient"):
                TOAST.queue(text, seconds)
        elif method.endswith(".search_again"):  # 0.39.0~beta2: a switch of the results changed the list
            self.search_again_at = time.time() + SEARCH_AGAIN_DELAY
        elif method.endswith(".ear_sync"):  # 0.39.2~beta8: "Synchronise by ear"
            self.ear_start_at = time.time()  # beta10: once the results window is closed (check_ear)
        elif method.endswith(".usage"):  # 0.40.5~beta4: a choice of the subtitle window, for the statistics
            payload = dict(payload)
            self.usage.add(payload.pop("video", None), **payload)
        elif method.endswith(".heard"):  # 0.39.2~beta5: the language heard said in the results
            self.settings = Settings()
            self.audio_changed_at = time.time()
        elif method.endswith(".pair_tracks"):  # 0.40.9~beta1: bilingual from the tracks of a stream
            self.pair_tracks(payload)
        elif method.endswith(".cards_now"):
            self.cards_now(quiet=bool(payload.get("quiet")))
        elif method.endswith(".voiceover_test"):  # feature/lektor: sound test once the video plays again
            self.voiceover_test()
        elif method.endswith(".cards_track"):
            self.cards_for_track(payload.get("video"), payload.get("number"))
        elif method.endswith(".attach") and current and current.id == payload.get("id"):
            current.attached = True
            current.loaded_batches = set(current.job.done)
            current.last_reload = time.time()

    def on_playback_started(self):
        if getattr(self, "stop_due", None):  # 2026-12-08: another video started before the last one was cleaned up
            due, self.stop_due, self.stop_closed_at = self.stop_due, None, None
            self.on_playback_stopped(ended=due[1])
        reattach = getattr(self, "voice_reattach", None)
        if reattach and time.time() - reattach[1] < 60:  # 0.5.5: the video opened again by Kodi (passthrough)
            self.voice_reattach = None  # 0.5.6: not a new playback (no automatic search, no new statistics)
            position = reattach[2] if len(reattach) > 2 else 0.0
            if position > RESUME_AFTER_REOPEN:  # 0.6.1 (user report): Kodi starts the video again from the start
                try:
                    self.player.seekTime(position)
                    log.info("Voice-over: video taken back to %.1f s after the passthrough change", position)
                except Exception:  # noqa: BLE001
                    log.exception("Voice-over: position not taken back")
            if reattach[0]:
                try:
                    self.player.setSubtitles(xbmcvfs.translatePath(reattach[0]))
                    log.info("Voice-over: subtitle loaded again after the passthrough change")
                except Exception:  # noqa: BLE001
                    log.exception("Voice-over: subtitle not loaded again")
            return
        self._sweep_cards()
        log_memory("playback started")  # 0.40.5~beta2
        self.usage.start(self._playing_file(), length=self._usage_length())
        self.usage_seen_at = time.time()
        self._daily_usage()
        self.play_started = time.time()
        self.resume_at = time.time() + RESUME_DELAY  # 0.39.2~beta17: what was not finished goes on
        self.auto_play_at = time.time() + AUTO_PLAY_DELAY if self.settings.auto_on_play else None
        prepare = self.settings.presearch and self.settings.online_enabled
        self.presearch_at = time.time() + PRESEARCH_DELAY if prepare else None

    def on_paused(self):
        """Phase 2 of the Context Cards (0.37.0~beta5): the cards of the scene, with their longer explanation."""
        from . import context_cards as cards

        self.usage.pause()  # 0.40.7~beta1: the time watched leaves the pauses out
        self._usage_where()

        try:
            if not (cards.enabled(self.settings) and self.settings.cards_pause_panel and self.shown_cards):
                return
            video = self.player.getPlayingFile() if self.player.isPlayingVideo() else ""
            if video != self.shown_cards[0]:
                return
            position = int(self.player.getTime() * 1000)
            index = None
            if self.settings.cards_pause_shown_only:  # beta18 (user request): only on a small card shown
                style = cards.card_style(self.settings)
                card = cards.shown_at(self.shown_cards[1], position, style.seconds, style.display)
                if card is None:
                    log.info("Context Cards: paused outside a card, no panel")
                    return
                index = sorted(self.shown_cards[1], key=lambda c: c.start).index(card)
            if self.pause_panel is None:
                self.pause_panel = cards.PausePanel()
            self.pause_panel.show(self.shown_cards[1], position, index=index)
            self.usage.count("cpause")  # 0.40.7~beta2: the explanations opened at a pause
        except Exception:
            log.exception("Context Cards: pause panel")

    def on_av_change(self):
        """A text track of the video chosen in Kodi's own subtitle menu gets its Context Cards (beta18; beta20: option
        "Track of the video chosen in Kodi's menu", when the cards are made automatically)."""
        from . import context_cards as cards

        try:  # 0.39.2~beta5 (user request): the cards follow the audio track played
            audio = current_audio()
            if audio is not None and audio != self.last_audio:
                if self.last_audio is not None:
                    self.audio_changed_at = time.time() + AUDIO_CHANGE_DELAY
                self.last_audio = audio
        except Exception:
            log.exception("Context Cards: audio track")
        try:
            # beta20 (user's plan): its own option "Track of the video chosen in Kodi's menu" (cards_embedded)
            if not (cards.enabled(self.settings) and self.settings.cards_embedded and self.settings.cards_auto):
                return
            video = self._playing_file()
            if not video or (self.cards_worker is not None and self.cards_worker.video == video
                             and self.cards_worker.is_alive()):
                return
            track = self.playing_embedded_track(video)
            if track is None or not track.language or (video, track.number) == self.learn_track:
                return
            target = self.settings.resolve_target()
            heard = self._heard(target)
            if not (heard and not languages.same_language(track.language, heard)) and \
                    languages.same_language(track.language, cards.explain_language(self.settings, target)) and \
                    not self.settings.cards_same_language:
                return
            self.learn_track = (video, track.number)
            origin = tr(32965, track.number, lang_name(track.language))
            self._start_as_is(video, lambda: _read_track(video, track), track.language, target,
                              {"origin": origin}, True, heard=heard)
        except Exception:
            log.exception("Context Cards: track chosen in Kodi")

    def cards_for_track(self, video, number):
        """beta19: "read as is + Context Cards" on a track of the video, now shown by Kodi itself: its cards,
        the track read in the background (no time limit: a stream may take minutes)."""
        if not video or (self.cards_worker is not None and self.cards_worker.video == video
                         and self.cards_worker.is_alive()):
            return False  # already being made (Kodi's track change was seen first)
        track = next((t for t in finder.embedded_tracks(video) if str(t.number) == str(number)), None)
        if track is None or not track.language:
            return False
        self.learn_track = (video, track.number)
        origin = tr(32965, track.number, lang_name(track.language))
        return self._start_as_is(video, lambda: _read_track(video, track), track.language,
                                 self.settings.resolve_target(), {"origin": origin}, False)

    def on_resumed(self):
        self.usage.resume()
        if self.pause_panel is not None:
            self.pause_panel.hide()

    def _sweep_cards(self):
        """Nothing of the cards may stay on the video window (0.37.0~beta6, user's Kodi 22)."""
        try:
            from . import context_cards as cards

            cards.sweep()
        except Exception:
            log.exception("Context Cards: sweep")

    def note_stopped(self, ended=False):
        """2026-12-08 (Graylog: on Windows, Kodi crashed twice while a video closed, the Context Cards being made):
        Kodi says the video stops while its player is still closing. Nothing is touched now (the message box is
        frozen at once); the cards, the box and the rest are stopped by ``check_stop_due`` once the player has
        closed."""
        try:
            from .toast import TOAST

            TOAST.frozen = True
        except Exception:  # noqa: BLE001
            pass
        self.stop_due = (time.time(), ended or bool(getattr(self, "stop_due", None) and self.stop_due[1]))
        log.info("Service: the video stops; cleaning up once Kodi has closed it")

    def check_stop_due(self, now=None):
        """The end of the video handled once Kodi's player has closed (``STOP_SETTLE_S`` without playing), or after
        ``STOP_MAX_S`` at most."""
        due = getattr(self, "stop_due", None)
        if not due:
            return False
        now = time.time() if now is None else now
        try:
            closing = self.player.isPlaying()
        except RuntimeError:
            closing = False
        if closing and now - due[0] < STOP_MAX_S:
            self.stop_closed_at = None
            return False
        if not closing:
            seen = getattr(self, "stop_closed_at", None) or now
            self.stop_closed_at = seen
            if now - seen < STOP_SETTLE_S and now - due[0] < STOP_MAX_S:
                return False
        self.stop_due, self.stop_closed_at = None, None
        self.on_playback_stopped(ended=due[1])
        return True

    def on_playback_stopped(self, ended=False):
        if getattr(self, "narrator", None) is not None:  # feature/lektor: the voice-over of this video
            self.narrator.stop()
            self._voice_usage(self.narrator)
            self.narrator = None
        if getattr(self, "voice_adjusted", None):  # 0.5.4: Kodi's sound settings as they were
            try:
                self.voice_sound(None, adjust=False)
            except Exception:  # noqa: BLE001
                log.exception("Voice-over: Kodi's sound settings not put back")
        self.on_resumed()
        try:
            from .toast import TOAST

            TOAST.close()
        except Exception:
            log.exception("Context Cards: box")
        self.ear_reset("playback stopped")  # 0.39.2~beta18
        self.shown_cards = None
        self.cards_applied = None
        self.cards_heard = None
        try:
            from .toast import TOAST

            TOAST.pending = []  # 0.40.2~beta1: messages kept for the box are not shown after the video
        except Exception:
            pass
        self.last_audio = None
        self.audio_changed_at = None
        self.learn_track = None
        if self.cards_worker is not None:  # 0.37.0~beta2 (user report): nothing more once the video stops
            if self.cards_worker.is_alive():
                self.cards_resume = self.cards_worker.video  # 0.39.2~beta17: its parts are kept, it goes on later
            self.cards_worker.stop()
            self.cards_worker = None
            self._close_cards_progress()
            log.info("Context Cards: stopped (playback stopped)")
        self._sweep_cards()
        self.play_started = None
        self.auto_play_at = None
        self.presearch_at = None
        self._send_usage(ended)
        self._release_memory()
        try:  # 2026-12-08: the player has closed: the box can be used again
            from .toast import TOAST

            TOAST.frozen = False
        except Exception:  # noqa: BLE001
            pass

    def _usage_length(self):
        try:
            return self.player.getTotalTime() if self.player.isPlayingVideo() else None
        except (RuntimeError, AttributeError):
            return None

    def _usage_where(self):
        """0.40.7~beta1: where the video is, kept for the usage statistics (it is gone once playback stops);
        0.40.7~beta2: how many Context Cards were reached."""
        try:
            if self.player.isPlayingVideo():
                position = self.player.getTime()
                self.usage.where(position, self.player.getTotalTime())
                if self.shown_cards and self.shown_cards[0] == self.usage.video:
                    reached = sum(1 for card in self.shown_cards[1] if card.start <= position * 1000)
                    self.usage.at_least("cshown", reached)
        except (RuntimeError, AttributeError, TypeError):
            pass

    def check_usage(self):
        if time.time() - (getattr(self, "usage_seen_at", 0) or 0) >= USAGE_EVERY:
            self.usage_seen_at = time.time()
            self._usage_where()

    def _send_usage(self, ended=False):
        """0.40.5~beta4 (user request): what SubTranslate did for the video, sent once (nothing when nothing
        was used); the display of the moment is added."""
        try:
            settings = self.settings
            if self.usage.fields.get("a"):
                self.usage.add(None, disp=settings.bilingual_layout if settings.bilingual else "simple",
                               style=getattr(settings, "message_style", "box"))
            self.usage.flush(settings, ended=ended)
        except Exception:
            log.exception("Usage statistics")

    def _daily_usage(self):
        """Once a day at most: the main settings (how SubTranslate is set up), with no video information."""
        from . import stats

        try:
            settings = self.settings
            if not stats.enabled(settings):
                return
            path = os.path.join(PROFILE_DIR, "stats.json")
            today = time.strftime("%Y-%m-%d")
            try:
                with open(path) as handle:
                    if json.load(handle).get("day") == today:
                        return
            except (IOError, OSError, ValueError):
                pass
            chain = settings.engine_chain()
            stats.send(settings, {
                "hb": True, "ui": xbmc.getLanguage(xbmc.ISO_639_1), "target": settings.resolve_target(),
                "bil": settings.bilingual, "layout": settings.bilingual_layout,
                # 2026-12-01 (user request: one meaning per field): the settings get their own names in the daily
                # message, "cards" and "eng" keeping what a video message says (cards made, service that translated)
                "cardson": getattr(settings, "cards_enabled", False),
                "cdisp": getattr(settings, "cards_display", "") if getattr(settings, "cards_enabled", False) else "",
                "style": getattr(settings, "message_style", "box"), "online": settings.online_enabled,
                "auto": settings.auto_on_play, "engset": chain[0].id if chain else "",
                "earsync": getattr(settings, "sync_video_track", ""),
                # 0.40.7~beta1 (user request): target chosen or Kodi's, the AI service of the cards
                "tmode": "auto" if settings.target_language in ("", "auto") else "manual",
                "cardsai": getattr(settings, "cards_service", ""),
                # 2026-12-02 (user request): the host of the "OpenAI-compatible" service when it is used
                "custhost": self._custom_host(settings) if "custom" in [e.id for e in chain] else "",
                **self._voice_daily()})
            ensure_dir(PROFILE_DIR)
            with open(path, "w") as handle:
                json.dump({"day": today}, handle)
        except Exception:
            log.exception("Usage statistics (daily)")

    def _voice_daily(self):
        """The voice-over settings in the daily message (2026-12-01, user request): on or off, and when on, the
        service, the kind of voice of the target language, chain and adjust."""
        from .. import features

        if not features.SPOKEN:
            return {}
        try:
            from .. import tts
            from . import voiceover

            if not voiceover.enabled():
                return {"voon": False}
            config = voiceover.voice_settings()
            voice = config.get("voice") or ""
            return {"voon": True, "vosvc": config["service"],
                    "vofam": tts.voice_family(config["service"], voice) if voice else "auto",
                    "vochain": bool(config.get("chain")), "voadj": voiceover.adjust_wanted()}
        except Exception:  # noqa: BLE001
            return {}

    def _release_memory(self):
        """0.40.5~beta2 (user request: memory): once a video stops, the finished translation (its cues and
        lines) is let go and Python's memory is tidied up (an unfinished one goes on: it is resumed later)."""
        import gc

        active = self.current
        if active is not None and (active.finished or active.cancelled):
            self.current = None
        collected = gc.collect()
        log_memory("playback stopped", collected)

    def presearch_check(self):
        """Prepared search: run the online search in the background, the subtitle window reuses it."""
        if self.presearch_at is None or time.time() < self.presearch_at:
            return False
        self.presearch_at = None
        if not self.player.isPlayingVideo():
            return False
        settings = self.settings

        def work():
            try:
                target = settings.resolve_target()
                outcome = online.search(settings, finder.current_media(), target, audio_language(target))
                log.info("Service: search prepared (%d result(s))", len(outcome.all_results))
            except Exception as err:  # never disturb playback
                log.warning("Service: prepared search failed: %s", err)

        self.presearch_thread = threading.Thread(target=work)
        self.presearch_thread.daemon = True
        self.presearch_thread.start()
        return True

    # -- jobs ------------------------------------------------------------------
    def _events(self, active, settings):
        """``on_event`` of the translator: services set aside / notified, and the activity published for the
        progress window (0.27.0)."""
        health = engine_health.event_handler(settings, engine_health.notifier(settings))

        def handle(kind, engine, data):
            health(kind, engine, data)
            if kind == "request" and not getattr(active, "announced", False):
                # 0.40.7~beta4 (user request): the service asked, said once (a translation from the cache asks none)
                active.announced = True
                notify(tr(33498, getattr(engine, "name", "?")), time_ms=3000, in_box=True)
            act = progress.activity(kind, engine, data)
            if act is not None:
                active.activity = act
                if not active.finished and not active.cancelled:
                    self._publish(active, "partial" if active.partial_ready else "running")

        return handle

    def _publish(self, active, state, **extra):
        status = {"id": active.id, "state": state, "path": active.path, "video": active.video,
                  "done": active.job.done_count if active.job else 0,
                  "total": active.job.total if active.job else 0,
                  "engine": active.job.engine_name if active.job else "",
                  "activity": active.activity}
        status.update(extra)
        set_status(status)

    def start(self, request, auto=False):
        """Start translating ``request`` (id, src, target, video, mode)."""
        self.settings = Settings()
        settings = self.settings
        job_id = str(request.get("id") or "auto-%d" % int(time.time() * 1000))
        src = request.get("src")
        target = languages.normalize(request.get("target")) or settings.resolve_target()
        video = request.get("video") or ""
        mode = "wait" if request.get("mode") == "wait" else "progressive"
        active = ActiveJob(job_id, None, src, video, target, mode, auto, None, request.get("origin"))
        if not auto:
            self.ear_reset("another subtitle translated")  # 0.39.2~beta18
            self._forget_cards("another subtitle translated")
        self.last_choice = "translation"
        previous = self.current
        if previous is not None and not previous.finished and not previous.cancelled:
            # 0.39.2~beta17: left before its end: its partial copies go; another video's is continued later
            self._abandon(previous, keep=previous.video != video)
        self.current = active
        try:
            text, enc = encoding.decode(read_bytes(src))
            active.source_text, active.release = text, request.get("release") or ""
            self._drop_resume(video)  # a new translation of this video (or the one continued, its source read)
            log.info("Service: translating %s (%s) to %s, %s mode", basename(src), enc, target, mode)
            chain = settings.engine_chain()
            if chain:  # 0.40.7~beta1: known at once (the one really used replaces it at the end)
                self.usage.add(video, eng=chain[0].id)
                if chain[0].id == "custom":  # 2026-12-02: which service it is (host only)
                    self.usage.add(video, custhost=self._custom_host(settings))
            # 0.40.7~beta2: how long it takes, whether a backup service took over
            active.usage_started = time.time()
            active.usage_first = chain[0].id if chain else ""
            active.usage_ids = {getattr(engine, "name", ""): engine.id for engine in chain}
            translator = pipeline.Translator(
                chain,
                cache=settings.cache(),
                max_failures=settings.service_failures,
                is_cancelled=lambda: active.cancelled or self.abortRequested(),
                sleep=self.waitForAbort,
                logger=log,
                on_event=self._events(active, settings),
            )
            active.translator = translator
            self._stop_other_cards(video, text)
            active.job = translator.start(text, settings.pipeline_options(target, video))
            if request.get("embedded"):
                self._read_rest(active, request["embedded"])
        except pipeline.TranslationError as err:
            return self._fail(active, err.code, str(err))
        except Exception as err:  # unreadable file...
            log.exception("Service: cannot start translation")
            return self._fail(active, "failed", str(err))
        ensure_dir(TEMP_DIR)
        source_lang = getattr(active.job, "detected", None) or filenames.language_from_filename(src)
        active.base = filenames.OutputNames(new_output_folder(), target, source_lang,
                                            request.get("release") or basename(src))
        active.path = active.base.path(settings.bilingual)
        if auto and settings.notify:
            notify(request.get("auto_message") or tr(32326, lang_name(target), active.origin), in_box=True)
        self._publish(active, "running")
        if active.job.complete:  # found in cache
            self._finish(active)
        return active

    def _stop_other_cards(self, video, text):
        """0.39.2~beta6 (user's log: the cards of the subtitle shown before went on during a new translation):
        another subtitle is chosen for this video: its cards stop, unless they are made from the same lines
        (then they serve the translation too, from the cache)."""
        from .. import context_cards as cards_module
        from .. import formats

        worker = self.cards_worker
        if worker is None or worker.video != video or not worker.is_alive():
            return False
        try:
            new = [(c.start, c.end, cards_module.plain(c.text)) for c in formats.parse_any(text)]
            same = not callable(worker.cues) and new == [(c.start, c.end, cards_module.plain(c.text))
                                                          for c in worker.cues]
        except Exception:
            same = False
        if same:
            log.info("Context Cards: the new subtitle has the same lines: its cards go on")
            return False
        worker.stop()
        self.cards_worker = None
        self._close_cards_progress()
        log.info("Context Cards: stopped (another subtitle chosen)")
        return True

    # -- unfinished work (0.39.2~beta17, user request) ----------------------------------------------------
    def _partial_copies(self, active):
        """Kodi's copies of the partial file (temp, next to the video, its subtitle folder)."""
        if not active.partial_hashes:
            return []
        folders = [("special://temp/", 2)]
        if finder.is_browsable(active.video):
            folders.append((dirname(active.video), 0))
        custom = kodi_setting("subtitles.custompath")
        if custom:
            folders.append((custom, 0))
        found = []
        for folder, depth in folders:
            for path, _ in finder._list_files(folder, depth, extensions=(".srt", ".ass")):
                try:
                    text, _ = encoding.decode(read_bytes(path))
                except Exception:
                    continue
                if text_hash(text) in active.partial_hashes:
                    found.append(path)
        return found

    def _abandon(self, active, keep):
        """A translation left before its end: Kodi's copies of its partial file are removed (Kodi would load them
        by themselves next time: half translated), and with ``keep`` it is noted to go on at the next viewing
        (its lines translated so far are in the cache)."""
        for path in self._partial_copies(active):
            try:
                xbmcvfs.delete(path)
                log.info("Service: partial copy removed: %s", path)
            except Exception as err:
                log.info("Service: partial copy %s not removed (%s)", path, err)
        if keep and active.video and active.source_text and active.target:
            folder = os.path.join(PROFILE_DIR, "resume")
            try:
                ensure_dir(folder)
                src = os.path.join(folder, hashlib.sha1(active.video.encode("utf-8")).hexdigest()[:16] + ".srt")
                with open(src, "w", encoding="utf-8") as handle:
                    handle.write(active.source_text)
            except (IOError, OSError) as err:
                log.info("Service: unfinished translation not kept (%s)", err)
                return
            records = _resume_records()
            records[active.video] = {"src": src, "target": active.target, "origin": active.origin,
                                     "release": active.release, "at": time.time()}
            _save_resume(records)
            log.info("Service: unfinished translation kept to go on: %s", basename(active.video))

    def _drop_resume(self, video):
        records = _resume_records()
        if video in records:
            src = records.pop(video).get("src")
            _save_resume(records)
            try:
                os.remove(src)
            except (OSError, TypeError):
                pass

    def check_resume(self, now=None):
        """A moment after a video starts: its translation not finished goes on (the same Kodi session: it is shown
        again; else continued from the cache), and its cards stopped with it go on (C2, user request)."""
        now = now or time.time()
        if self.resume_at is None or now < self.resume_at:
            return False
        self.resume_at = None
        video = self._playing_file()
        if not video:
            return False
        active = self.current
        if active is not None and not active.finished and active.video == video:
            if not active.attached:  # still translating since the video stopped: shown again
                active.auto = True
                if active.partial_ready:
                    active.attached = True
                    self._load(active, self._write_partial(active))
                notify(tr(33469, lang_name(active.target)), time_ms=6000, in_box=True)
                log.info("Service: translation still going on, shown again")
            return True
        record = _resume_records().get(video)
        if record and now - record.get("at", 0) <= RESUME_HOURS * 3600 and os.path.isfile(record.get("src", "")):
            if self._has_target_subtitle(record["target"]):
                log.info("Service: unfinished translation not continued (a subtitle in the language is there)")
                self._drop_resume(video)
                return False
            log.info("Service: unfinished translation continued: %s", basename(video))
            self.start({"src": record["src"], "target": record["target"], "video": video, "mode": "progressive",
                        "origin": record.get("origin"), "release": record.get("release"),
                        "auto_message": tr(33469, lang_name(record["target"]))}, auto=True)
            return True
        if record:
            self._drop_resume(video)
        if self.cards_resume == video:
            self.cards_resume = None
            log.info("Context Cards: stopped with the video, continued")
            return self.cards_now(quiet=True)
        return False

    def _fail(self, active, code, message):
        if active.job is not None and not getattr(active.job, "complete", False):
            self._abandon(active, keep=True)  # 0.39.2~beta17: continued at the next viewing (quota...)
        active.finished = True
        set_status({"id": active.id, "state": "error", "error": code, "message": message})
        self.usage.add(active.video, err=code)
        log.error("Service: translation failed: %s (%s)", message, code)
        if active.attached or active.auto:
            notify(tr(32327, error_message(code, message)), error=True, time_ms=8000, in_box=True)
        return active

    def _position(self, active):
        """Playback position (ms) when the job's video is playing, else None."""
        try:
            if active.video and self.player.isPlayingVideo() and self.player.getPlayingFile() == active.video:
                return int(self.player.getTime() * 1000)
        except RuntimeError:
            pass
        return None

    def _load(self, active, text):
        """Write ``text`` to the job file and load it in the player."""
        write_text(active.path, text)
        if self._position(active) is not None:
            self.player.setSubtitles(xbmcvfs.translatePath(active.path))
            self.last_loaded = (active.path, time.time())
            log.info("Service: subtitle (re)loaded, %d/%d lines translated", active.job.done_count, active.job.total)
        active.loaded_batches = set(active.job.done)
        active.last_reload = time.time()

    def _write_partial(self, active):
        # The display mode may have changed since the start: file name follows it.
        active.path = active.base.path(self.settings.bilingual)
        text = self.settings.render_output(active.job.source_cues, active.job.render())
        active.partial_hashes.add(text_hash(text))
        cache = self.settings.cache()
        if cache is not None:
            cache.register_output(text)  # never offered as a source
        return text

    def _read_rest(self, active, info):
        """Embedded track of a stream: only the part around the position was read; the whole track is read
        here, in the background, then swapped in by ``step`` (same file, so the same entry in Kodi)."""
        import threading

        from .. import embedded

        active.rest_state = "running"

        def work():
            stats = {}
            try:
                video = info.get("video") or active.video
                tracks = [t for t in finder.embedded_tracks(video) if str(t.number) == str(info.get("track"))]
                if not tracks:
                    raise embedded.NotQuick("track not found")
                reader = finder.VideoReader(video)
                try:
                    active.full_text = embedded.extract(
                        reader, tracks[0], open_reader=lambda: finder.VideoReader(video),
                        workers=finder.EMBEDDED_WORKERS, stats=stats,
                        should_stop=lambda: active.cancelled or active.finished or self.abortRequested()
                        or self.current is not active)
                finally:
                    reader.close()
                log.info("Service: whole embedded track read: %s", stats)
            except Exception as err:
                active.rest_state = "failed"
                log.warning("Service: cannot read the rest of the embedded track: %s (%s)", err, stats)

        thread = threading.Thread(target=work)
        thread.daemon = True
        thread.start()

    def _swap_full(self, active):
        """The whole embedded track is read: translate it instead, keeping the lines already translated."""
        text, active.full_text = active.full_text, None
        try:
            job = active.translator.start(text, self.settings.pipeline_options(active.target, active.video))
        except pipeline.TranslationError as err:
            active.rest_state = "failed"
            log.warning("Service: whole embedded track unusable: %s", err)
            return
        reused = job.adopt(active.job)
        active.job = job
        active.rest_state = "done"
        active.loaded_batches = set()
        log.info("Service: whole embedded track: %d lines, %d already translated", job.total, reused)
        if active.attached and self._position(active) is not None:
            self._load(active, self._write_partial(active))

    def step(self):
        """Translate one batch of the current job; False when idle."""
        active = self.current
        if active is None or active.finished or active.job is None:
            return False
        if active.full_text is not None:
            self._swap_full(active)
        job = active.job
        position = self._position(active)
        try:
            self._run_batch(job, position)
        except pipeline.Cancelled:
            return False
        except pipeline.TranslationError as err:
            self._fail(active, err.code, str(err))
            return False
        if self.current is not active or active.cancelled:
            return False
        waiting_rest = active.rest_state == "running"  # first part of an embedded track: the rest comes
        if job.complete and not waiting_rest:
            self._finish(active)
            return True
        if not active.partial_ready and active.mode != "wait":
            ref = position if position is not None else 0
            window = self.settings.first_window_minutes * 60000
            if job.covered_until(ref) >= ref + window or job.complete:
                text = self._write_partial(active)
                write_text(active.path, text)
                active.partial_ready = True
                if active.auto:
                    active.attached = True
                    self._load(active, text)
                    if self.settings.notify:
                        notify(tr(32324, lang_name(active.target)), in_box=True)
                self._publish(active, "partial")
                return True
        elif active.attached and position is not None and self._needs_reload(active, position):
            self._load(active, self._write_partial(active))
        self._publish(active, "partial" if active.partial_ready else "running")
        return not (job.complete and waiting_rest)  # idle until the rest of the embedded track is read

    def _run_batch(self, job, position):
        """One batch, beside the service's loop (0.40.4~beta8, user's log: services failing one after the other kept
        the loop busy for minutes, so the box of the sync by ear could not come back after a key). Meanwhile the box
        and the sync by ear keep going."""
        from .toast import TOAST

        failed = []

        def work():
            try:
                job.run_next(position)
            except BaseException as err:  # given back to the loop below
                failed.append(err)
        worker = threading.Thread(target=work, name="SubTranslate batch")
        worker.daemon = True
        worker.start()
        while worker.is_alive():
            worker.join(0.05)
            if not worker.is_alive():
                break
            if self.waitForAbort(0.05):  # Kodi closes: the batch is dropped
                raise pipeline.Cancelled()
            try:
                self.check_ear()  # first: its box comes before the messages waiting
                TOAST.tick()
            except Exception:
                log.exception("Service: box during a batch")
        if failed:
            raise failed[0]

    def _needs_reload(self, active, position):
        if time.time() - active.last_reload < RELOAD_INTERVAL:
            return False
        job = active.job
        for index in job.done - active.loaded_batches:
            start, end = job.times[index]
            if end >= position - 5000 and start <= position + RELOAD_AHEAD_MS:
                return True
        return False

    def _finish(self, active):
        try:
            result = active.job.finalize()
        except pipeline.TranslationError as err:
            return self._fail(active, err.code, str(err))
        active.finished = True
        self._drop_resume(active.video)
        # 0.39.2~beta5: cards kept from before only when they explain what is heard
        own = self._cards_from(result.detected_source or getattr(active.base, "source_lang", None), active.target)
        preferred, final, alternate = write_both_outputs(self.settings, active.base, active.job.source_cues,
                                                         result.text, cards=None if own else [])
        active.path = preferred
        pending = self.pending_named
        if pending and pending.get("video") == active.video and pending.get("path") not in (preferred, alternate):
            # 0.39.2~beta6 (user's log: the copy named before the cards were added was shown afterwards, without
            # the stars): the copy to show is the final file
            pending["path"] = preferred
            pending["alternate"] = alternate if self.settings.load_both else ""
            log.info("Service: named copy to show: %s", basename(preferred))
        remember_output(active.video, active.base, active.target)
        simple_text = result.text
        bilingual_text = final if self.settings.bilingual else read_text(alternate)
        self._replace_partial_copies(active, simple_text, bilingual_text)
        video = active.video if finder.is_browsable(active.video) else None
        if self.settings.save_next_to_video and video:
            copy = join(dirname(video), filenames.output_name(active.src, active.target, video,
                                                              self.settings.output_extension))
            try:
                write_text(copy, final)
            except Exception as err:
                log.warning("Cannot save %s: %s", copy, err)
        add_usage(result.usage)
        used = [getattr(active, "usage_ids", {}).get(name, name) for name in (result.engines_used or [])]
        started = getattr(active, "usage_started", None)
        if (used or [""])[0] == "custom":  # 2026-12-02: which service the OpenAI-compatible one is (host only)
            self.usage.add(active.video, custhost=self._custom_host(self.settings))
        self.usage.add(active.video, eng=(used or [""])[0], cached=bool(result.from_cache),
                       lang="%s-%s" % (result.detected_source or "", active.target),
                       # 0.40.7~beta2: seconds, lines, backup service used, progressive or wait
                       tsec=str(int(time.time() - started)) if started and not result.from_cache else "",
                       lines=str(result.cues if isinstance(result.cues, int) else len(result.cues or [])),
                       trmode=active.mode,
                       fb=bool(used) and (len(set(used)) > 1 or used[0] != getattr(active, "usage_first", used[0])))
        if not result.from_cache:
            add_history(active.video, active.origin, result.detected_source, active.target,
                        result.engines_used, result.cues)
        if active.auto and not active.attached:
            active.attached = True  # automatic job done in one go (short subtitle, or from the cache)
        if active.attached:
            self._load(active, final)
            if not self.settings.load_both:
                log.info("Service: other version not added (option off)")
            elif self._position(active) is None:
                log.info("Service: other version not added (the video does not play any more)")
            else:
                # 0.33.0 (user report): added a moment later, once Kodi has shown the final file, and the
                # final file selected again (three quick additions in a row lost the other version).
                self.pending_alternate = (time.time() + ALTERNATE_DELAY, active.video, alternate)
                log.info("Service: other version to add: %s", basename(alternate))
            # 0.40.2~beta1 (user request: fewer messages): "Start translated..." said already: no second message
            if self.settings.notify and not active.partial_ready:
                notify(finished_message(result.detected_source, active.target, active.origin, result.engines_used),
                       in_box=True)
        self._publish(active, "done", cues=result.cues, engines=result.engines_used, cached=result.from_cache,
                      source=result.detected_source)
        if getattr(active.base, "cards", False):  # shown at once, from the cache: kept for the pause panel
            from . import context_cards as cards

            self.shown_cards = (active.video, cards.lookup(self.settings, active.job.source_cues,
                                                           result.detected_source, active.target) or [])
            self.shown_cards_key = _names_key(active.base)
            if self.shown_cards[1] and self._position(active) is not None:
                self._cards_ready(self.shown_cards[1])  # beta9: made before, told too
        # Not made yet (else shown at once, from the cache); 0.37.0~beta4: only with "Make the cards automatically"
        # beta7 (user's log): not for a video that does not play any more
        elif self.settings.cards_auto and self._position(active) is not None and (
                self.settings.cards_embedded or not _from_video_track(active.src)):
            self.start_translation_cards(active.job.source_cues, result.detected_source, active.target,
                                         active.video, release=active.origin or "")
        log.info("Service: translation finished (%d cues)", result.cues)

    def _replace_partial_copies(self, active, simple_text, bilingual_text):
        """Kodi may have stored the partial file (next to the video...): update those copies."""
        for path in self._partial_copies(active):
            # Same format as the copy: an .ass copy gets the bilingual version.
            write_text(path, bilingual_text if path.lower().endswith(".ass") else simple_text)
            log.info("Service: partial copy %s replaced by the final translation", path)

    @staticmethod
    def _custom_host(settings):
        """Host of the "OpenAI-compatible" service's address, for the usage statistics (``stats.custom_host``)."""
        from . import stats

        try:
            return stats.custom_host((settings.engine_configs.get("custom") or {}).get("base_url", ""))
        except Exception:  # noqa: BLE001 - never the service
            return ""

    def _voice_quota(self):
        """2026-12-02: the greyed free allowance follows the service and voice chosen (written only when it changed,
        so writing it does not call this again and again)."""
        try:
            from .. import features

            if features.SPOKEN:
                from . import voiceover

                voiceover.refresh_quota()
        except Exception:  # noqa: BLE001
            log.exception("Voice-over: free allowance not shown")

    def _note_changes(self, before, after):
        """0.40.7~beta1 (user request): the settings changed while a video plays, for the usage statistics."""
        try:
            if (before.bilingual, before.bilingual_layout) != (after.bilingual, after.bilingual_layout):
                self.usage.changed("disp")
            if bool(getattr(before, "cards_enabled", False)) != bool(getattr(after, "cards_enabled", False)):
                self.usage.changed("cards")
            if before.target_language != after.target_language:
                self.usage.changed("target")
        except Exception:
            log.exception("Usage statistics (changes)")

    def change_display(self):
        """Single <-> bilingual switched during a translation: reload the partial file now."""
        old = self.settings
        self.settings = Settings()
        self._note_changes(old, self.settings)
        active = self.current
        if active is None or active.finished or active.job is None or not active.attached:
            return
        self._load(active, self._write_partial(active))
        log.info("Service: display mode changed, subtitle reloaded (%s)", basename(active.path))

    def refresh_display(self, line_length_changed=False):
        """Display settings changed: show the subtitle being played again with them, without translating.

        During a translation the partial file is rebuilt; afterwards the last
        translation of this video is rebuilt from its original and translated cues.
        """
        settings = self.settings
        active = self.current
        if active is not None and not active.finished and active.job is not None:
            active.job.options.max_line_length = settings.max_line_length
            active.job.options.rewrap = settings.rewrap
            if active.attached:
                self._load(active, self._write_partial(active))
                log.info("Service: display updated")  # 0.40.2~beta1: seen on screen, no message
            return True
        try:
            video = self.player.getPlayingFile() if self.player.isPlayingVideo() else ""
        except RuntimeError:
            video = ""
        last = last_output()
        target = last.get("target")
        original_path = last.get("original")
        # The plain translation (0.37.0); before, the simple version was it.
        simple_path = last.get("translation") or last.get("simple")
        if not video or last.get("video") != video or not target or not original_path:
            return False
        if not (xbmcvfs.exists(original_path) and xbmcvfs.exists(simple_path)):
            return False
        from .. import segments, subtitle

        original = subtitle.parse_srt(read_text(original_path))
        translated_text = read_text(simple_path)
        if line_length_changed and settings.rewrap:
            cues = segments.rewrap_cues(subtitle.parse_srt(translated_text), settings.max_line_length)
            translated_text = subtitle.compose_srt(cues)
        # A new folder: Kodi does not reload a file it already shows; the names stay the same.
        if last.get("names"):
            new_base = filenames.OutputNames.from_dict(last["names"]).in_folder(new_output_folder())
        else:  # translation made by an older version
            stem = re.sub(r"(\.v\d+)?\.%s$" % re.escape(target), "", last.get("base", ""))
            new_base = "%s.v%d.%s" % (stem, int(time.time()) % 100000, target)
        # 0.39.2~beta1: the cards shown (also the first ones, while the rest is being made) are kept, and the
        # cards still to come go to the new files.
        worker = self.cards_applied
        follow = (worker is not None and worker.kind != "as_is" and worker.video == video and worker.applied
                  and hasattr(new_base, "cards") and worker.applied[0].to_dict() == last.get("names"))
        shown = self.shown_cards[1] if follow and self.shown_cards and self.shown_cards[0] == video else None
        preferred, _, alternate = write_both_outputs(settings, new_base, original, translated_text, cards=shown)
        state = self.ear
        if state and state.get("video") == video and hasattr(new_base, "to_dict") and \
                json.dumps(last.get("names"), sort_keys=True) in (state.get("key"), state.get("own_key")):
            # 0.39.2~beta18: a display change writes the same subtitle again: its points are kept
            state["own_key"], state["own_path"] = json.dumps(new_base.to_dict(), sort_keys=True), preferred
        if self.shown_cards_key == json.dumps(last.get("names"), sort_keys=True) and hasattr(new_base, "to_dict"):
            self.shown_cards_key = _names_key(new_base)  # 0.40.1~beta2: the same subtitle, written again
        remember_output(video, new_base, target)
        if follow:
            worker.applied = (new_base, original, translated_text, worker.applied[3])
        self.player.setSubtitles(xbmcvfs.translatePath(preferred))
        if settings.load_both:
            self.pending_alternate = (time.time() + 2, video, alternate)
        log.info("Service: display updated")  # 0.40.2~beta1: seen on screen, no message
        log.info("Service: subtitle display updated (%s)", basename(preferred))
        return True

    # -- Context Cards (0.37.0) ------------------------------------------------------------
    def start_cards(self, cues, source, target, video, kind, extra=None, quiet=True):
        """Make the cards of the subtitle shown, in the background (applied by ``check_cards``)."""
        from . import context_cards as cards

        if not cards.enabled(self.settings) or not cues or not video:
            return False
        target = cards.explain_language(self.settings, target)  # beta18: the language of the explanations
        if source and languages.same_language(source, target) and not self.settings.cards_same_language:
            return False  # explained in the same language: not for learners (0.39.2~beta5: unless asked)
        if not cards.ai_services(self.settings):
            if not quiet:
                cards.in_box(tr(33341), 7)  # 0.40.4~beta4 (user request): in the box only
            log.info("Context Cards: no AI service configured")
            return False
        if self.cards_worker is not None:
            self.cards_worker.stop()
        self._close_cards_progress()
        from .common import media_info

        self.cards_worker = cards.Worker(self.settings, cues, source, target, video, kind, extra,
                                         media=media_info())
        self.cards_worker.quiet = quiet
        if self.settings.cards_early:  # beta12: from the playback position, shown before the end
            try:
                if self.player.isPlayingVideo() and self.player.getPlayingFile() == video:
                    self.cards_worker.start_ms = int(self.player.getTime() * 1000)
            except RuntimeError:
                pass
        self.cards_progress = cards.Progress(self.settings.cards_progress, settings=self.settings)
        self.cards_worker.start()
        log.info("Context Cards: making the cards (%s, %s lines)", kind, "?" if callable(cues) else len(cues))
        return True

    def start_cards_as_is(self, payload, quiet=True, only_cached=False):
        """A subtitle in another language loaded as is: cards in the target language. ``only_cached``
        ("Make the cards automatically" off): shown only when they were made before."""
        from .. import formats
        from . import context_cards as cards

        if not (self.settings.cards_as_is or payload.get("vo")) and quiet:  # VO section: always (0.39.0~beta1)
            return False
        try:
            text, _ = encoding.decode(read_bytes(payload["src"]))
            cues = formats.parse_any(text)
        except Exception as err:
            log.info("Context Cards: cannot read %s (%s)", payload.get("src"), err)
            return False
        heard = self._heard(payload.get("target"))
        via = bool(heard and payload.get("lang") and not languages.same_language(payload["lang"], heard))
        if only_cached and (via or not cards.cached(self.settings, cues, payload.get("lang"), payload.get("target"))):
            log.info("Context Cards: not made automatically (option off)")
            return False
        return self._start_as_is(payload.get("video"), lambda: cues, payload.get("lang"), payload.get("target"),
                                 payload, quiet, heard=heard)

    def _heard(self, target):
        """The language heard (0.39.2~beta3), or None when unknown (``common.heard_language``)."""
        return heard_language()  # 0.39.2~beta4: the track played, not the file's original one (beta5: unknown
        # -> None: the cards then come from the subtitle itself, as before)

    def _start_as_is(self, video, read, lang, target, extra, quiet, heard=None):
        """Cards of a subtitle read as is. 0.39.2~beta3 (user request): the cards explain what is heard. A
        subtitle in another language than the audio's (yours, or a third one) gets the cards of the original
        version: its subtitle is found and synchronised in the background (``pairing.original_cues``), the
        cards are made from it and shown on the lines of the subtitle read."""
        from . import context_cards as cards
        from . import pairing

        heard = heard or self._heard(target)
        self.cards_heard = heard
        if not self._explained(heard, target):
            return False
        if not (lang and heard and not languages.same_language(lang, heard)):
            return self.start_cards(read, lang, target, video, "as_is", extra, quiet=quiet)
        extra = dict(extra or {}, via=heard, lang=lang)
        release = extra.get("origin") or ""
        media = finder.current_media()

        holder = {}

        def read_original():
            shown = read() if callable(read) else read
            if not shown:
                return None
            extra["display_cues"] = shown
            # 0.39.2~beta6 (user's log: the tracks of a stopped video were still read): this worker, not the
            # service's current one (None once stopped)
            return pairing.original_cues(self.settings, video, shown, heard, release, media,
                                         should_stop=lambda: bool(getattr(holder.get("worker"), "cancelled", False)))

        log.info("Context Cards: %s subtitle, audio in %s: cards from the original version", lang, heard)
        started = self.start_cards(read_original, heard, target, video, "as_is", extra, quiet=quiet)
        holder["worker"] = self.cards_worker
        return started

    def _explained(self, heard, target):
        """False when the audio is in the language of the explanations (yours) and the cards are not wanted for
        it (0.39.2~beta5: option "Also when the audio is in the language of the explanations")."""
        from . import context_cards as cards

        if heard and languages.same_language(heard, cards.explain_language(self.settings, target)) and \
                not self.settings.cards_same_language:
            log.info("Context Cards: the audio is in the language of the explanations (%s): none", heard)
            return False
        return True

    def _cards_from(self, source, target):
        """True when the cards of a subtitle in ``source`` explain what is heard (or the audio is unknown)."""
        heard = self._heard(target)
        if not heard or not source:
            return True  # not known: as before
        return languages.same_language(source, heard) and self._explained(heard, target)

    def start_translation_cards(self, cues, source, target, video, quiet=True, release=""):
        """Cards of a translation (or of a bilingual pair). 0.39.2~beta5 (user request: the cards follow what is
        heard): the original subtitle is in the language heard: from it; else from the subtitle in the language
        heard, found and synchronised (``pairing.original_cues``); none when the audio is in your language."""
        from . import pairing

        heard = self._heard(target)
        self.cards_heard = heard
        if not self._explained(heard, target):
            return False
        if not heard or not source or languages.same_language(source, heard):
            return self.start_cards(cues, source, target, video, "translation", quiet=quiet)
        media = finder.current_media()
        holder = {}

        def read_original():
            return pairing.original_cues(self.settings, video, cues, heard, release, media,
                                         should_stop=lambda: bool(getattr(holder.get("worker"), "cancelled", False)))

        log.info("Context Cards: %s subtitle translated, audio in %s: cards from that language", source, heard)
        started = self.start_cards(read_original, heard, target, video, "translation", {"via": heard}, quiet=quiet)
        holder["worker"] = self.cards_worker
        return started

    def _strip_cards(self, video):
        """The audio is now in your language (0.39.2~beta5): the subtitle shown again without its cards (kept in
        the cache: they come back at once with the audio they explain)."""
        worker = self.cards_applied
        if worker is None or not worker.applied or worker.video != video:
            return False
        if worker.kind == "as_is":
            self._write_as_is_cards(worker, [], worker.applied)
            self._reload_shown(False, worker.applied, worker=worker)
        else:
            names, original, translated, target = worker.applied
            if last_output().get("names") != names.to_dict():
                return False
            preferred, _, alternate = write_both_outputs(self.settings, names, original, translated, cards=[],
                                                         keep_names=True)
            self._reload_shown(False, preferred, alternate if self.settings.load_both else None, worker=worker)
        self.shown_cards = (video, [])
        return True

    def _ear_base(self, video):
        """The subtitle shown by SubTranslate, on its own timing: a translation / pair (its original, its
        translation) or a subtitle read as is; with the cards shown. None for another subtitle."""
        from .. import formats, subtitle

        shown = list(self.shown_cards[1]) if self.shown_cards and self.shown_cards[0] == video else []
        last = last_output()
        translation = last.get("video") == video and last.get("names") and last.get("original")
        payload = self.last_as_is if self.last_as_is and self.last_as_is.get("video") == video and \
            self.last_as_is.get("src") else None
        worker = self.cards_applied if self.cards_applied is not None and self.cards_applied.video == video else None
        state = self.ear if self.ear and self.ear.get("video") == video else None
        # beta15 (user's log: a translation made before was moved and shown instead of the subtitle read as is,
        # with its full-width background): the subtitle shown decides, by the name of its stream
        name = current_subtitle_name()
        if name is not None:
            if state and state.get("own_path") and shown_file(name, [state["own_path"]]):
                return state["base"]
            as_is_paths = [payload["src"]] if payload else []
            if worker is not None and worker.kind == "as_is" and isinstance(worker.applied, str):
                as_is_paths.append(worker.applied)
            if payload and shown_file(name, as_is_paths):
                translation = None
            elif translation and shown_file(name, [last.get("simple"), last.get("bilingual")], any_cards=True):
                payload = None
            else:
                # beta19 (user report): Kodi shows its own copy of the subtitle chosen ("(External)", named after
                # the video). beta20 (user request): any external subtitle (another add-on, a local file): its file
                # is looked for where Kodi keeps them; SubTranslate's own when its text is
                found = self._external_file(video, name)
                if found is None:
                    if (payload or translation) and _kodi_copy(name):
                        if payload and (self.last_choice == "as_is" or not translation):
                            translation = None
                        else:
                            payload = None
                    else:
                        log.info("Sync by ear: the file of the subtitle shown (%r) is not found", name)
                        return None
                else:
                    path, text = found
                    same_as_is = payload and _same_text(text, payload["src"])
                    cache = self.settings.cache()
                    ours = cache is not None and cache.is_own_output(text)
                    if same_as_is:
                        translation = None
                    elif translation and ours:
                        payload = None
                    else:
                        log.info("Sync by ear: external subtitle %s", path)
                        return {"kind": "as_is", "key": path, "cues": formats.parse_any(text), "cards": [],
                                "payload": {"video": video, "src": path, "origin": basename(path),
                                            "lang": filenames.language_from_filename(path) or
                                            languages.normalize(current_subtitle().get("language") or "")}}
        elif worker is not None:  # not known: the one whose cards are shown
            if worker.kind == "as_is":
                translation = None
            else:
                payload = None
        # beta2 of 0.40.1 (user report): the cards shown are taken only when they belong to this subtitle
        if translation:
            key = json.dumps(last["names"], sort_keys=True)
            translated = subtitle.parse_srt(read_text(last.get("translation") or last["simple"]))
            return {"kind": "translation", "key": key, "names": last["names"], "target": last.get("target"),
                    "original": subtitle.parse_srt(read_text(last["original"])), "translated": translated,
                    "cards": shown if self.shown_cards_key == key else [],
                    "heard_lang": last["names"].get("source_lang"), "my_lang": last.get("target"),
                    "mine_cues": translated}
        if payload:
            own = worker is not None and worker.kind == "as_is" and worker.extra.get("src") == payload["src"]
            display = worker.extra.get("display_cues") if own else None
            cues = display or formats.parse_any(encoding.decode(read_bytes(payload["src"]))[0])
            via = bool(worker is not None and own and worker.extra.get("via"))
            return {"kind": "as_is", "key": payload["src"], "payload": payload, "cues": cues,
                    "cards": shown if self.shown_cards_key == payload["src"] else [], "via": via,
                    "heard_lang": worker.extra.get("via") if via else payload.get("lang"),
                    "my_lang": payload.get("lang"),
                    "heard_cues": worker.cues if via and isinstance(worker.cues, list) else None}
        return None

    def _external_file(self, video, name):
        """beta20: ``(path, text)`` of the external subtitle shown, looked for where Kodi keeps them (its temp
        folder, the subtitle folder of its settings, the video's folder): the name of the stream, or a copy named
        after the video / TempSubtitle; the newest; None when not found."""
        info = current_subtitle()
        if not info or info.get("isexternal") is False:
            return None
        label = xbmc.getLocalizedString(21602) or "(External)"
        bare = (name or "").replace(label, "").replace("(External)", "").strip().lower()
        stem = os.path.splitext(basename(video.split("?")[0].split("|")[0]))[0].lower()
        folders = [("special://temp/", 2)]
        if finder.is_browsable(video):
            folders.append((dirname(video), 0))
        custom = kodi_setting("subtitles.custompath")
        if custom:
            folders.append((custom, 0))
        language = languages.normalize(info.get("language") or "")
        found = []
        for folder, depth in folders:
            try:
                files = finder._list_files(folder, depth, extensions=(".srt", ".ass", ".ssa", ".vtt"))
            except Exception:
                continue
            for path, _ in files:
                file_stem = os.path.splitext(basename(path))[0].lower()
                if bare and bare not in ("tempsubtitle",):
                    match = bare in file_stem
                else:
                    match = (bool(stem) and file_stem.startswith(stem)) or file_stem.startswith("tempsubtitle")
                if not match:
                    continue
                lang = filenames.language_from_filename(path)
                if language and lang and not languages.same_language(lang, language):
                    continue
                try:
                    when = os.path.getmtime(xbmcvfs.translatePath(path))
                except OSError:
                    when = 0
                found.append((when, path))
        for _, path in sorted(found, reverse=True):
            try:
                return path, encoding.decode(read_bytes(path))[0]
            except Exception:
                continue
        return None

    def check_voiceover(self, now=None):
        """feature/lektor, step 3: the voice-over of the video playing, every VOICE_EVERY seconds: started when on and
        lines can be read, given the lines again (a translation in progress gains lines), stopped otherwise."""
        from .. import features

        if not features.SPOKEN:
            return
        now = now or time.time()
        if now - self.voice_checked_at < VOICE_EVERY:
            return
        self.voice_checked_at = now
        from . import voiceover

        try:
            video = self.player.getPlayingFile() if self.player.isPlayingVideo() else ""
        except RuntimeError:
            video = ""
        narrator = self.narrator
        on = voiceover.enabled()
        if on and voiceover.adjust_wanted():  # 0.6.2: passthrough off while the voice-over is on
            position = self._voice_position() / 1000.0 if video else 0.0
            shown = self.shown_subtitle(video) if video else None
            if voiceover.passthrough_off() and video:  # turned on during a video: Kodi opens it again
                self.voice_reattach = (shown, time.time(), position)
        elif not video:  # put back between two videos only (never a reopen during one)
            voiceover.passthrough_restore()
        if not on and getattr(self, "voice_adjusted", None):
            self.voice_sound(video, adjust=False)  # 0.5.5: turned off during the video: put back now
        if narrator is not None and (narrator.stopped or narrator.video != video or not on):
            narrator.stop()
            if narrator.video != video or not on:
                self._voice_usage(narrator)
                self.narrator = None
            return
        if not video or not on:
            return
        signature = self.voice_signature(video)
        if narrator is not None and signature is not None and signature == getattr(self, "voice_signed", None):
            return  # 0.5.2: nothing new to read: the subtitle is not read and parsed again
        lines, language = self.voice_lines(video)
        self.voice_signed = signature
        if not lines:
            if getattr(self, "voice_noted", None) != video:  # 0.3.1: said once per video, in Kodi's log
                self.voice_noted = video
                voiceover._kodi_log("on, but nothing to read yet for this video (no translation or subtitle "
                                    "chosen with SubTranslate)")
            return
        if narrator is not None and language and narrator.language != language:  # another subtitle, language
            narrator.stop()
            self._voice_usage(narrator)
            self.narrator = narrator = None
        if narrator is None:
            if getattr(self, "voice_adjusted", None) != video and voiceover.adjust_wanted():
                # 0.5.6 (user decision): only once there is something to read (nothing touched for a video without
                # subtitle); if Kodi opens the video again (passthrough), the subtitle shown is loaded again
                self.voice_sound(video, adjust=True)
            elif not voiceover.adjust_wanted() and getattr(self, "voice_warned", None) != video:
                blocking = voiceover.blockers()  # 0.6.0: not adjusted: said once per video when the voice is blocked
                self.voice_warned = video
                if blocking:
                    voiceover._kodi_log("Kodi's settings stop the voice: %s" % ", ".join(blocking))
                    notify(tr(voiceover.BLOCKED), time_ms=8000, in_box=True)
            self.narrator = narrator = voiceover.Narrator(video, language, self._voice_position,
                                                          lambda: bool(xbmc.getCondVisibility("Player.Paused")))
            narrator.set_lines(lines)
            narrator.start()
        else:
            narrator.set_lines(lines)

    def _voice_usage(self, narrator):
        """The voice-over of a video in its usage statistics (2026-12-01, user request), once per narrator."""
        if getattr(narrator, "usage_noted", False):
            return
        narrator.usage_noted = True
        try:
            from . import voiceover

            fields = voiceover.usage_fields(narrator)
            if narrator.video == self.usage.video:  # 0.41.4: several narrators for a video (voice, translation):
                for key in voiceover.COUNTS:  # their counts added up, not the last one alone
                    try:
                        fields[key] = str(int(fields[key]) + int(self.usage.fields.get(key, 0)))
                    except (KeyError, TypeError, ValueError):
                        pass
            self.usage.add(narrator.video, **fields)
            voiceover.refresh_quota(narrator.config)  # 2026-12-02: the characters used, after each video
        except Exception:  # noqa: BLE001 - never the service
            log.exception("Voice-over: usage not noted")

    def _voice_position(self):
        try:
            if not self.player.isPlaying():  # 0.5.5: getTime then makes Kodi log "EXCEPTION: not playing"
                return 0
            return int(self.player.getTime() * 1000)
        except RuntimeError:
            return 0

    def voice_sound(self, video, adjust):
        """Kodi's sound settings for the voice-over (0.5.4) changed or put back. 0.5.5: when the passthrough changes
        during playback, Kodi opens the video again and drops the external subtitle: the one shown is loaded again
        when the video is back (``on_playback_started``)."""
        from . import voiceover

        shown = self.shown_subtitle(video) if video else None
        position = self._voice_position() / 1000.0 if video else 0.0  # 0.6.1: where the video was
        changed = voiceover.adjust_kodi_sound() if adjust else voiceover.restore_kodi_sound()
        self.voice_adjusted = video if adjust else None
        if adjust and changed:
            notify(tr(voiceover.ADJUSTED), time_ms=5000, in_box=True)
        if video and voiceover.PASSTHROUGH in changed:  # Kodi opens the video again: not a new playback
            self.voice_reattach = (shown, time.time(), position)
            if shown:
                voiceover._kodi_log("passthrough changed: the subtitle will be loaded again (%s)" % basename(shown))
        return changed

    def shown_subtitle(self, video):
        """The subtitle file SubTranslate gave Kodi for this video (0.5.5), or None."""
        try:
            active = self.current
            if active is not None and active.video == video and not active.cancelled and active.attached:
                return active.path
            as_is = self.last_as_is
            if as_is and as_is.get("video") == video and self.last_choice == "as_is" and as_is.get("src"):
                return as_is["src"]
            last = last_output()
            if last.get("video") == video:
                bilingual = getattr(self.settings, "bilingual", False) and last.get("bilingual")
                return bilingual or last.get("simple")
            if as_is and as_is.get("video") == video and as_is.get("src"):
                return as_is["src"]
        except Exception:  # noqa: BLE001
            pass
        return None

    def voice_signature(self, video):
        """What the lines read depend on (0.5.2): the translation running and its progress, else the files and
        their dates. None when it cannot be told (the lines are then read again)."""
        try:
            active = self.current
            if active is not None and active.video == video and not active.cancelled and active.job is not None:
                job = active.job
                return ("job", id(job), len(getattr(job, "done", ()) or ()), job.result is not None)
            as_is = self.last_as_is if self.last_as_is and self.last_as_is.get("video") == video else None
            last = last_output()
            path = (last.get("translation") or last.get("simple")) if last.get("video") == video else None
            files = [p for p in (path, as_is and as_is.get("src")) if p]
            return ("files", self.last_choice, tuple((p, os.path.getmtime(p)) for p in files if os.path.exists(p)))
        except Exception:  # noqa: BLE001
            return None

    def voice_lines(self, video):
        """The lines the voice-over reads for this video, and their language: the translation running (its lines
        already translated), the last translation, or the subtitle loaded as is (the subtitle shown).
        VoiceOver 0.5.1 (user decision): no choice of reading the original any more."""
        from .. import narration, subtitle

        try:
            active = self.current
            if active is not None and active.video == video and not active.cancelled and active.job is not None:
                job = active.job
                if job.result is not None:
                    return narration.lines_from(subtitle.parse_srt(job.result.text)), active.target
                cues = subtitle.parse_srt(job.render())
                return narration.lines_from(cues, narration.originals(job.source_cues)), active.target
            as_is = self.last_as_is
            as_is = as_is if as_is and as_is.get("video") == video and as_is.get("src") else None
            last = last_output()
            path = last.get("translation") or last.get("simple")
            if last.get("video") == video and path and not (as_is and self.last_choice == "as_is"):
                return narration.lines_from(subtitle.parse_srt(read_text(path))), last.get("target")
            if as_is:  # the subtitle read as is (the last one chosen)
                from .. import formats

                cues = subtitle.parse_srt(formats.to_srt(read_text(as_is["src"])))
                return narration.lines_from(cues), as_is.get("lang") or as_is.get("target")
        except Exception as err:  # noqa: BLE001 - never the service
            log.info("Voice-over: lines not read (%s)", err)
        return [], None

    def voiceover_test(self):
        """Voice-over sound test (feature/lektor), in the background: it waits for the video to play again."""
        from . import voiceover

        thread = threading.Thread(target=voiceover.run_when_playing, kwargs={"aborted": self.abortRequested},
                                  name="SubTranslate voice-over test")
        thread.daemon = True
        thread.start()
        return thread

    def ear_sync(self):
        """"Synchronise by ear" (0.39.2~beta8; beta21, user's design). Kodi never jumps by itself and nothing runs out:
        for each point the box proposes a line near the position (it follows the user's jumps), OK locks it, the user
        looks for it freely (jumps back or forward) and presses OK when it is heard. Point 1 moves the subtitle at
        once (the shift); point 2, anywhere else in the film, adds the speed; Back on point 2: the shift only.
        A subtitle whose file is not found: OK when a subtitle appears, then OK when its line is heard: Kodi's
        subtitle delay is set (the shift only)."""
        video = self._playing_file()
        base = self._ear_base(video) if video else None
        if base is None:
            info = current_subtitle() if video else {}
            if info.get("isexternal") is False:  # beta20 (user decision): a track of the video is in sync already
                notify(tr(33471), time_ms=7000, in_box=True)
                return False
            if not info:
                notify(tr(33452), time_ms=7000, in_box=True)
                return False
            self._reset_kodi_subtitle_delay()
            self.ear = {"video": video, "kind": "nofile", "phase": "appear", "key": None, "points": []}
            self.usage.count("ears")  # 0.40.7~beta2: tries
            return self._ear_show()
        self._reset_kodi_subtitle_delay()
        state = self.ear
        # beta12: the files written by a previous point are the same subtitle (its first timing is kept)
        if not state or state.get("video") != video or base["key"] not in (state.get("key"), state.get("own_key")):
            state = self.ear = {"video": video, "key": base["key"], "base": base}
            self.usage.count("ears")  # 0.40.7~beta2: tries
        state.update(kind="file", points=[], point=1, phase="choose", line=None)
        return self._ear_show()

    def _ear_position(self):
        try:
            return int(self.player.getTime() * 1000)
        except RuntimeError:
            return None

    def _ear_propose(self, state, position):
        """The line proposed near the position (beta21): the next one after a silence, from 2 s ahead."""
        from . import resync

        base = state["base"]
        cues = base["original"] if base["kind"] == "translation" else base["cues"]
        alignment = resync.ear_alignment(state["points"])
        return resync.next_line(cues, alignment, position, ahead_ms=EAR_AHEAD_MS, within_ms=EAR_WITHIN_MS)

    def _ear_text(self, state):
        from .. import context_cards as cards_module
        from . import resync

        if state["kind"] == "nofile":
            return tr(33477 if state["phase"] == "appear" else 33478)
        line = state["line"]
        text = cards_module.plain(self._ear_line_text(state, line))
        text = text if len(text) <= EAR_TEXT_MAX else text[:EAR_TEXT_MAX - 3].rstrip() + "..."
        near = cards_module.clock(resync.ear_alignment(state["points"]).apply(line.start))
        if state["phase"] == "choose":
            return tr(33473 if state["point"] == 1 else 33476, near, text)
        return tr(33474, state["point"], text, near)

    def _ear_line_text(self, state, line):
        """0.40.2~beta3 (user request: a Japanese line, unreadable, in a translation into French): the line to look
        for in the language heard when it is written like yours, else in your language (the translation, or the
        subtitle read as is), when it is known at the same time; setting "heard" / "mine" to choose."""
        base = state["base"]
        heard_text, heard_lang, mine_text, mine_lang = line.text, base.get("heard_lang"), None, base.get("my_lang")
        others = base.get("mine_cues") or []
        if others:
            same = [c for c in others if abs(c.start - line.start) <= 50] or \
                [c for c in others if c.start < line.end and c.end > line.start]
            mine_text = same[0].text if same else None
        if base["kind"] == "as_is" and base.get("heard_cues"):  # its own text is yours, the original is known
            mine_text, mine_lang = line.text, base.get("my_lang")
            same = [c for c in base["heard_cues"] if c.start < line.end and c.end > line.start]
            heard_text = same[0].text if same and same[0].text.strip() else None
        mode = getattr(self.settings, "ear_line_language", "auto")
        if mode == "heard":
            return heard_text or mine_text or line.text
        if mode == "mine":
            return mine_text or heard_text or line.text
        if heard_text and (not mine_text or not heard_lang or not mine_lang or
                           languages.same_script(heard_lang, mine_lang)):
            return heard_text
        return mine_text or heard_text or line.text

    def _ear_show(self):
        """The box of the step, waiting for OK (any other key goes to the video and the box comes back)."""
        from .toast import TOAST

        state = self.ear
        if state["kind"] == "file" and state["phase"] == "choose":
            position = self._ear_position()
            line = self._ear_propose(state, position or 0)
            if line is None:
                notify(tr(33453), time_ms=7000, in_box=True)
                return self._ear_end(state)
            state["line"] = line
        state["ok"] = None
        reaction = getattr(self.settings, "ear_reaction_ms", 300)

        def ok():
            position = self._ear_position()
            if position is not None:
                state["ok"] = position if state["kind"] == "nofile" else position - reaction

        if not TOAST.wait_ok(self._ear_text(state), ok, EAR_BOX_SECONDS):
            return self._ear_end(state)
        log.info("Sync by ear: %s, point %s, %s", state["kind"], state.get("point"), state["phase"])
        return True

    def _ear_end(self, state):
        state["phase"] = None
        return False

    def check_ear(self, now=None):
        """The steps of the sync by ear (beta21): OK, Back, and the proposal that follows the position."""
        from . import context_cards as cards
        from . import resync
        from .toast import TOAST

        now = now or time.time()
        if self.ear_start_at is not None:  # beta10: the results window first closes (else its Back closed the box)
            if not player_alone():  # 0.40.1~beta1: back on the player, no window or menu left (no time limit)
                return False
            self.ear_start_at = None
            self.ear_sync()
            return False
        state = self.ear
        if not state or not state.get("phase"):
            return False
        if self._playing_file() != state["video"]:
            self.ear_reset("another video")
            return False
        if state.get("ok") is None:
            if TOAST.dialog is not None and TOAST.capture is not None and not player_alone():
                TOAST.close(keep_waiting=True)  # 0.40.1~beta1: a menu over the video: the box steps aside
                return False
            if TOAST.cancelled or not TOAST.waits_ok:  # Back (or the box gone)
                if state["kind"] == "file" and state.get("point") == 2:
                    notify(tr(33475), time_ms=6000, in_box=True)  # the shift of point 1 is kept
                    self.usage.add(state["video"], a="ear", ear="file1")
                else:
                    notify(tr(33470), time_ms=6000, in_box=True)
                return self._ear_end(state)
            if state["kind"] == "file" and state["phase"] == "choose":  # the proposal follows the jumps
                position = self._ear_position()
                shown = resync.ear_alignment(state["points"]).apply(state["line"].start)
                if position is not None and (position > shown or shown - position > EAR_WITHIN_MS):
                    line = self._ear_propose(state, position)
                    if line is not None and line is not state["line"]:
                        state["line"] = line
                        TOAST.update(self._ear_text(state))
            return False
        pressed, state["ok"] = state["ok"], None
        if state["kind"] == "nofile":
            if state["phase"] == "appear":
                state["appeared"], state["phase"] = pressed, "hear"
                return self._ear_show()
            delay = pressed - state["appeared"]  # the line heard after its subtitle: the subtitle comes later
            self._kodi_subtitle_delay(delay)
            self.usage.add(state["video"], a="ear", ear="nofile")
            cards.in_box(tr(33479, delay / 1000.0), 6)
            log.info("Sync by ear without the file: Kodi's subtitle delay %+d ms", delay)
            return self._ear_end(state)
        if state["phase"] == "choose":  # OK locks the line: now look for it
            state["phase"] = "search"
            return self._ear_show()
        state["points"] = state["points"] + [(state["line"].start, pressed)]
        alignment = resync.ear_alignment(state["points"])
        self.usage.add(state["video"], earoff=str(int(round(abs(getattr(alignment, "offset", 0) or 0) / 1000.0))))
        self._apply_ear(state["video"], state["base"], alignment)
        log.info("Sync by ear: %d point(s): %r", len(state["points"]), alignment)
        if state["point"] == 1:  # applied at once (user decision), then point 2 (its box says it)
            state["point"], state["phase"] = 2, "choose"
            return self._ear_show()
        cards.in_box(ear_result_message(state["points"]), 9)
        self.usage.add(state["video"], a="ear", ear="file2", speed=resync.ear_outcome(state["points"])[1])
        return self._ear_end(state) or True

    def _reset_kodi_subtitle_delay(self):
        """0.40.3~beta8 (user request): a sync by ear starts from Kodi's subtitle delay at zero. A delay set before
        (player menu, a sync without the file; Kodi keeps it per video) would shift every point."""
        label = xbmc.getInfoLabel("Player.SubtitleDelay")  # "-1.200 s"
        try:
            delay_ms = int(round(float(label.split()[0].replace(",", ".")) * 1000))
        except (ValueError, IndexError):
            return
        if delay_ms:
            self._kodi_subtitle_delay(delay_ms)  # Kodi's value goes back to 0: the subtitles move by as much
            log.info("Sync by ear: Kodi's subtitle delay %+d ms set back to zero", delay_ms)

    def _kodi_subtitle_delay(self, later_ms):
        """The subtitles shown ``later_ms`` later (negative: earlier), by Kodi's subtitle delay (steps of 0.1 s).

        0.40.4~beta10 (user's log: the subtitle went further from the dialogue): Kodi's value is "ahead" when
        positive ("Ahead by", ``Player.SubtitleDelay``), so SubtitleDelayPlus brings the subtitles EARLIER and
        SubtitleDelayMinus LATER; the actions were the other way round since the sync without the file came."""
        steps = int(round(later_ms / 100.0))
        action = "Action(SubtitleDelayMinus)" if steps > 0 else "Action(SubtitleDelayPlus)"
        for _ in range(abs(steps)):
            xbmc.executebuiltin(action)

    def _forget_cards(self, why):
        """0.40.1~beta2 (user report: the cards of the subtitle shown before went on the one chosen after): another
        subtitle is chosen: the cards shown, the cards being made (their parts are kept) and the one to go on are
        forgotten; the new subtitle gets its own."""
        if self.cards_worker is not None:
            self.cards_worker.stop()
            self.cards_worker = None
            self._close_cards_progress()
        self.shown_cards, self.shown_cards_key, self.cards_applied, self.cards_resume = None, None, None, None
        log.info("Context Cards: the cards of the subtitle shown before are forgotten (%s)", why)

    def _keep_moved_cards(self, base, alignment, found):
        """0.40.1~beta2: the cards moved with the subtitle (sync by ear) are kept for it: not made again."""
        from .. import context_cards as cards_module
        from . import context_cards as cards
        from . import resync

        if not found:
            return
        try:
            if base["kind"] == "translation":
                names = base["names"]
                cues, source, target = resync.apply(base["original"], alignment), names.get("source_lang"), \
                    base.get("target")
            elif not base.get("via"):
                payload = base["payload"]
                cues, source, target = resync.apply(base["cues"], alignment), payload.get("lang"), \
                    payload.get("target")
            else:
                return  # made from the original version: placed again by their quotes when asked
            from ..subtitle import compose_srt, parse_srt

            cues = parse_srt(compose_srt(cues))  # as written (times below zero become zero)
            target = cards.explain_language(self.settings, target)
            key = cards_module.cache_key(cues, source, target, cards.options(self.settings))
            cards.store().put(key, found, "moved")
        except Exception:
            log.exception("Context Cards: moved cards not kept")

    def ear_reset(self, why):
        """0.39.2~beta18 (user request): the points count again from zero (another subtitle, another video)."""
        from .toast import TOAST

        if self.ear is None and self.ear_start_at is None:
            return False
        if self.ear is not None and self.ear.get("phase") and TOAST.waits_ok:
            TOAST.close()
        if self.ear is not None and not self.ear.get("points"):
            self.usage.count("earx")  # 0.40.7~beta2: given up before the first point
        self.ear, self.ear_start_at = None, None
        log.info("Sync by ear: points cleared (%s)", why)
        return True

    def _apply_ear(self, video, base, alignment):
        """The subtitle shown written again on the new timing (and its cards), in a new folder, and shown."""
        from .. import context_cards as cards_module
        from ..subtitle import compose_srt

        from . import context_cards as cards
        from . import resync

        if self.cards_worker is not None and self.cards_worker.video == video:
            self.cards_worker.stop()  # made on the old timing
            self.cards_worker = None
            self._close_cards_progress()
        found = resync.apply_cards(base["cards"], alignment)
        if base["kind"] == "translation":
            names = filenames.OutputNames.from_dict(base["names"]).in_folder(new_output_folder())
            preferred, _, alternate = write_both_outputs(
                self.settings, names, resync.apply(base["original"], alignment),
                compose_srt(resync.apply(base["translated"], alignment)), cards=found)
            remember_output(video, names, base["target"])
            if self.ear is not None:
                self.ear["own_key"] = json.dumps(names.to_dict(), sort_keys=True)
                self.ear["own_path"] = preferred
            self.player.setSubtitles(xbmcvfs.translatePath(preferred))
            if self.settings.load_both:
                self.pending_alternate = (time.time() + ALTERNATE_DELAY, video, alternate)
        else:
            payload = base["payload"]
            lang = payload.get("lang")
            names = filenames.OutputNames(new_output_folder(), lang, lang, source_name=payload.get("origin") or "",
                                          merged=True, cards=bool(found))
            moved = resync.apply(base["cues"], alignment)
            if found:
                text = cards_module.add_to_ass(cards_module.single_ass(moved, self.settings.subtitle_background),
                                               found, cards.card_style(self.settings))
            else:
                text = compose_srt(moved)
            write_text(names.simple, text)
            if self.ear is not None:
                self.ear["own_path"] = names.simple
            self.player.setSubtitles(xbmcvfs.translatePath(names.simple))
        self.cards_applied = None  # the cards shown are now in the new files
        self.shown_cards = (video, found)
        if base["kind"] == "translation":
            self.shown_cards_key = _names_key(names)
        else:
            self.shown_cards_key = base["key"]
        self._keep_moved_cards(base, alignment, found)

    def check_audio_change(self, now=None):
        """A new audio track (0.39.2~beta5, user request): the cards follow it, a few seconds after the last
        change (tracks are often stepped through)."""
        from . import context_cards as cards

        if not self.audio_changed_at or (now or time.time()) < self.audio_changed_at:
            return False
        self.audio_changed_at = None
        settings = self.settings
        video = self._playing_file()
        worker = self.cards_worker
        if not (cards.enabled(settings) and video) or not (
                (self.shown_cards and self.shown_cards[0] == video) or (worker is not None and worker.video == video)):
            return False
        target = settings.resolve_target()
        heard = self._heard(target)
        if heard is None:
            cards.in_box(tr(33440), 7)
            return False
        if heard == self.cards_heard:
            return False
        log.info("Context Cards: audio now in %s (cards decided for %s)", heard, self.cards_heard)
        if worker is not None:
            worker.stop()
            self.cards_worker = None
            self._close_cards_progress()
        if not self._explained(heard, target):
            self.cards_heard = heard
            if self._strip_cards(video):
                cards.in_box(tr(33430, lang_name(heard)), 6)
            return True
        if self.cards_now(quiet=True):  # 0.40.2~beta1: the progress of the cards says it
            return True
        return False

    def cards_now(self, quiet=False):
        """"Generate the cards now" (settings, results): for the subtitle being played. ``quiet`` (0.39.0~beta1):
        asked by the Context Cards switch of the results, nothing said when there is nothing to explain."""
        from .. import subtitle
        from . import context_cards as cards

        self.settings = Settings()  # just turned on from the results: the settings may not be read again yet
        try:
            video = self.player.getPlayingFile() if self.player.isPlayingVideo() else ""
        except RuntimeError:
            video = ""
        last = last_output()
        as_is = video and self.last_as_is and self.last_as_is.get("video") == video
        if as_is and self.last_choice == "as_is":  # 0.40.1~beta2 (user report): the last subtitle chosen first
            return self.start_cards_as_is(dict(self.last_as_is, vo=True), quiet=quiet)
        if video and last.get("video") == video and last.get("original"):
            names = last.get("names") or {}
            cues = subtitle.parse_srt(read_text(last["original"]))
            return self.start_translation_cards(cues, names.get("source_lang"), last.get("target"), video,
                                                quiet=quiet, release=names.get("source_name") or "")
        if as_is:
            return self.start_cards_as_is(dict(self.last_as_is, vo=True), quiet=quiet)
        track = self.playing_embedded_track(video) if video else None
        if track is not None and not self.settings.cards_embedded:  # off by default (beta6, user decision)
            if not quiet:
                notify(tr(33373), time_ms=8000, in_box=True)
            return False
        if track is not None:  # a text track of the video shown by Kodi itself (0.37.0~beta5)
            origin = tr(32965, track.number, lang_name(track.language) if track.language else tr(32966))
            return self._start_as_is(video, lambda: _read_track(video, track), track.language,
                                     self.settings.resolve_target(), {"origin": origin}, quiet)
        if not quiet:
            notify(tr(33345), time_ms=7000, in_box=True)
        return False

    def playing_embedded_track(self, video):
        """The text track of the video file that Kodi shows (not an external file), or None."""
        from .common import jsonrpc

        players = jsonrpc("Player.GetActivePlayers") or []
        player = next((p.get("playerid") for p in players if p.get("type") == "video"), None)
        if player is None:
            return None
        props = jsonrpc("Player.GetProperties", playerid=player,
                        properties=["currentsubtitle", "subtitleenabled", "subtitles"]) or {}
        current = props.get("currentsubtitle") or {}
        if not props.get("subtitleenabled") or not current:
            return None
        external = (xbmc.getLocalizedString(21602) or "(External)", "(External)")
        if current.get("name") in external or current.get("isexternal"):
            return None
        tracks = finder.embedded_tracks(video)
        language = languages.normalize(current.get("language") or "") or ""
        same = [t for t in tracks if (t.language or "") == language and
                bool(t.forced) == bool(current.get("isforced"))] or \
            [t for t in tracks if (t.language or "") == language]
        named = [t for t in same if t.name and t.name == current.get("name")]
        if named:
            return named[0]
        if len(same) > 1:  # the n-th track of this language among Kodi's internal ones
            internal = [x for x in props.get("subtitles") or [] if x.get("name") not in external
                        and (languages.normalize(x.get("language") or "") or "") == language]
            rank = next((i for i, x in enumerate(internal) if x.get("index") == current.get("index")), 0)
            return same[min(rank, len(same) - 1)]
        return same[0] if same else None

    def _cards_notices(self, worker):
        """0.40.7~beta4 (user request): the AI asked for the cards, then the one that takes over, in the box."""
        from . import context_cards as cards

        notices = getattr(worker, "notices", None)
        while notices:
            try:
                cards.in_box(notices.pop(0), 4)
            except Exception:
                log.exception("Context Cards: message")

    def check_cards(self):
        """Cards ready: the subtitle shown is written again with them and reloaded."""
        if getattr(self, "stop_due", None):
            return False  # 2026-12-08: the video is closing: no subtitle loaded, no box, until Kodi has closed it
        from . import context_cards as cards

        from .toast import TOAST

        TOAST.tick()
        worker = self.cards_worker
        if worker is None:
            return False
        self._cards_notices(worker)
        if worker.is_alive():
            if self.cards_progress is not None:
                try:
                    self.cards_progress.update(worker)
                except Exception:
                    log.exception("Context Cards: progress")
            self._note_cards_stream(worker)
            if self.settings.cards_early and worker.version != worker.shown_version:
                try:
                    self._early_cards(worker)
                except Exception:
                    log.exception("Context Cards: early cards")
            return False
        self.cards_worker = None
        self._close_cards_progress()
        if worker.cancelled:
            return False
        if worker.result is None:  # 0.40.4~beta4 (user request): the end messages in the box only
            if worker.wrong_language:  # beta16: a model that ignores the language asked (allam-2-7b)
                cards.in_box(tr(33399, ", ".join(worker.wrong_language)), 10)
            elif worker.error == "no_vo":  # 0.39.2~beta3: said even when quiet (why there are no cards)
                cards.in_box(tr(33429, lang_name(worker.extra.get("via") or worker.source)), 8)
            elif worker.error == "no_ai":
                cards.in_box(tr(33341), 7)
            elif worker.failure_text:  # 0.40.7~beta4 (user request): every AI failed: said, automatic cards too,
                if not worker.quiet or self.cards_failed_for != worker.video:  # once per video
                    cards.in_box(worker.failure_text, 7)
                self.cards_failed_for = worker.video
                self.usage.add(worker.video, cerr=worker.error_code)
            elif not worker.quiet:
                cards.in_box(tr(33344, worker.error), 7)
            return False
        video = self._playing_file()
        if video != worker.video:
            return False  # kept in the cache: shown next time
        if not worker.result:
            if worker.applied is None and not worker.quiet:  # 0.40.2~beta1: only when asked
                cards.in_box(tr(33343), 6)
            return False
        if not self._apply_cards(worker, worker.result, video):
            return False
        if not worker.shown_version:  # 0.40.2~beta1: "... ready, more coming" said already: one message
            self._cards_ready(worker.result, quiet=worker.quiet)
        self.usage.add(video, cards=getattr(self.settings, "cards_display", "card"),
                       csrc=worker.kind + ("-vo" if (worker.extra or {}).get("via") else ""),
                       cai=getattr(worker, "engine_name", "") or "",
                       cfb=bool(getattr(worker, "switched", False)),  # 0.40.7~beta4: another AI took over
                       ncards=str(len(worker.result)),  # 0.40.7~beta2: how many, and how long they took
                       csec=str(int(max(0, time.time() - (getattr(worker, "created_at", None) or time.time())))))
        log.info("Context Cards: subtitle reloaded with %d card(s)", len(worker.result))
        return True

    def _reload_shown(self, first, preferred, alternate=None, worker=None):
        """Load the subtitle written with the cards. Again (beta12, early cards): both versions were written
        again in the same files; the version being shown is loaded again (the single or the bilingual one, the
        user's choice is kept); the other one is read when the user picks it. Another subtitle shown: left as
        it is.

        beta22 (user's Kodi 22 log: the early cards stayed, the later ones never appeared): loading the same
        file again did not make that Kodi read it again (no "Opening stream" after the first time). Kodi reads
        a file each time its stream is selected: another stream is selected for a moment, then this one. The
        stream shown is recognised by its name or by its index, noted after the first load."""
        path = preferred
        index = None
        if not first:
            name = current_subtitle_name()
            index = current_subtitle_index()
            if name is not None:
                path = shown_file(name, [preferred, alternate])
                kodi_index = getattr(worker, "kodi_index", None)
                if not path and kodi_index is not None and index == kodi_index:
                    path = preferred  # Kodi names the stream otherwise (its name was not recognised)
            if not path:
                log.info("Context Cards: another subtitle is shown (%r, stream %s): not reloaded", name, index)
                return None
        self.player.setSubtitles(xbmcvfs.translatePath(path))
        pending = self.pending_named
        if first and pending and worker is not None and pending.get("video") == worker.video:
            # 0.40.4~beta11 (user's log: the well-named copy, written before the cards, was shown after them and
            # hid the cards): the copy to show is the one with the cards
            pending["path"] = path
            pending["alternate"] = alternate if (alternate and self.settings.load_both) else ""
            log.info("Service: named copy to show: %s", basename(path))
        if not first:
            self._read_again(index)
        log.info("Context Cards: subtitle %s (stream %s): %s", "loaded" if first else "read again", index,
                 basename(path))
        return path

    def _read_again(self, index):
        """Make Kodi read the subtitle of stream ``index`` again: another stream, then this one."""
        if index is None:
            return False
        try:
            count = len(self.player.getAvailableSubtitleStreams())
        except RuntimeError:
            return False
        if count < 2:
            return False
        self.player.setSubtitleStream(1 if index == 0 else 0)
        self.player.setSubtitleStream(index)
        return True

    def _note_cards_stream(self, worker, now=None):
        """The index of the stream of the subtitle with the cards, noted a few seconds after it was loaded."""
        if worker is None or getattr(worker, "kodi_index", None) is not None or not worker.applied:
            return
        if (now or time.time()) - (worker.shown_at or 0) < 3:
            return
        index = current_subtitle_index()
        if index is not None:
            worker.kodi_index = index

    def _playing_file(self):
        try:
            return self.player.getPlayingFile() if self.player.isPlayingVideo() else ""
        except RuntimeError:
            return ""

    def _early_cards(self, worker, now=None):
        """beta12 (user request): the first cards are shown before the end, as soon as the next
        ``EARLY_AHEAD_MS`` of the video or ``EARLY_CARDS`` cards ahead of the position are ready; then
        again at most every ``EARLY_EVERY`` seconds, in the same file (Kodi updates the same subtitle)."""
        now = now or time.time()
        found, covered = worker.partial, worker.covered
        if not found or (worker.shown_version and now - worker.shown_at < EARLY_EVERY):
            return False
        video = self._playing_file()
        if video != worker.video:
            return False
        try:
            position = int(self.player.getTime() * 1000)
        except RuntimeError:
            return False
        ahead = sum(1 for card in found if card.start >= position)
        far = bool(covered) and covered[0] <= position + EARLY_AHEAD_MS and covered[1] - position >= EARLY_AHEAD_MS
        if not far and ahead < EARLY_CARDS:
            return False
        first = worker.applied is None
        version = worker.version
        if not self._apply_cards(worker, found, video, final=False):
            return False
        worker.shown_version, worker.shown_at = version, now
        if first and not (worker.quiet and self.settings.cards_progress == "off"):
            from . import context_cards as cards

            cards.in_box(tr(33395, len(found)), 6)  # 0.40.4~beta3 (user request): never a Kodi notification
        log.info("Context Cards: %d card(s) shown before the end (%s ahead)", len(found), ahead)
        return True

    def _apply_cards(self, worker, found, video, final=True):
        """Write the subtitle shown with ``found`` and load it. The first time in a new folder; then in the
        same files (beta12), so that Kodi updates the subtitle instead of adding one to its list."""
        first = worker.applied is None
        if worker.kind == "as_is":
            path = self._write_as_is_cards(worker, found, worker.applied)
            worker.applied = path
            self._reload_shown(first, path, worker=worker)
        else:
            from .. import subtitle

            if first:
                last = last_output()
                if last.get("video") != video or not last.get("names"):
                    return False
                names = filenames.OutputNames.from_dict(last["names"]).in_folder(new_output_folder())
                original = subtitle.parse_srt(read_text(last["original"]))
                translated = read_text(last.get("translation") or last["simple"])
                worker.applied = (names, original, translated, last.get("target"))
            names, original, translated, target = worker.applied
            if not first and last_output().get("names") != names.to_dict():
                return False  # another subtitle was chosen meanwhile
            preferred, _, alternate = write_both_outputs(self.settings, names, original, translated,
                                                         cards=found)
            if first:
                remember_output(video, names, target)
            self._reload_shown(first, preferred, alternate if self.settings.load_both else None, worker=worker)
            if first and self.settings.load_both:
                self.pending_alternate = (time.time() + ALTERNATE_DELAY, video, alternate)
        self.shown_cards = (video, found)
        self.shown_cards_key = worker.extra.get("src") if worker.kind == "as_is" else _names_key(worker.applied[0])
        self.cards_applied = worker
        return True

    def restyle_cards(self):
        """0.39.2~beta1 (user request): the look of the cards changed during playback (small card, star,
        position, size...): the subtitle shown is written again with the cards it already has (no AI call) and
        read again by Kodi. Cards shown at once from the cache (no worker): the translation is rebuilt."""
        video = self._playing_file()
        if not video or not self.shown_cards or self.shown_cards[0] != video or not self.shown_cards[1]:
            return False
        worker = self.cards_applied
        if worker is None or not worker.applied or worker.video != video:
            return self.refresh_display()
        if not self._apply_cards(worker, self.shown_cards[1], video):
            return False
        log.info("Service: display updated")  # 0.40.2~beta1: seen on screen, no message
        log.info("Context Cards: look changed, subtitle written again (%d card(s))", len(self.shown_cards[1]))
        return True

    def _cards_ready(self, cards, quiet=True):
        """"Context Cards ready (15) - next one at 12:34". beta9 (user report: no notification at all): shown
        whatever "Show a notification when done" says, unless the progress is set to "Nothing"."""
        from .. import context_cards as cards_module

        if quiet and self.settings.cards_progress == "off":
            return
        try:  # beta6: say when the first card comes (15 cards in an hour: one every 4 minutes)
            coming = cards_module.next_after(cards, int(self.player.getTime() * 1000))
        except RuntimeError:
            coming = None
        message = (tr(33370, len(cards), cards_module.clock(coming.start)) if coming
                   else tr(33340, len(cards)))
        from . import context_cards as cards

        cards.in_box(message, 7)  # 0.40.4~beta3 (user request): in the box only, never a Kodi notification

    def _close_cards_progress(self):
        if self.cards_progress is not None:
            self.cards_progress.close()
            self.cards_progress = None

    def _write_as_is_cards(self, worker, found=None, name=None):
        """``ST·EN Ctx <release>.en.ass``: the subtitle as it is, with the cards (``name``: written again)."""
        from .. import context_cards as cards_module
        from . import context_cards as cards

        # 0.39.2~beta3: cards of the original version shown on the subtitle read (another language)
        shown = worker.extra.get("display_cues") or worker.cues
        lang = worker.extra.get("lang") if worker.extra.get("display_cues") else worker.source
        text = cards_module.add_to_ass(cards_module.single_ass(shown, self.settings.subtitle_background),
                                       worker.result if found is None else found, cards.card_style(self.settings))
        if not name:
            name = filenames.OutputNames(new_output_folder(), lang, lang,
                                         source_name=worker.extra.get("origin") or worker.extra.get("src") or "",
                                         merged=True, cards=True).simple
        write_text(name, text)
        cache = self.settings.cache()
        if cache is not None:
            cache.register_output(text)
        return name

    # -- single / bilingual versions ---------------------------------------------------
    def _add_alternate(self, path, timeout=5.0):
        """Add the other version to Kodi's subtitle list, keeping the one being shown.

        Kodi adds a subtitle asynchronously and then shows it: wait until it is
        really in the list before selecting the previous one again.
        """
        index = current_subtitle_index()
        try:
            before = len(self.player.getAvailableSubtitleStreams())
        except RuntimeError:
            before = None
        self.player.setSubtitles(xbmcvfs.translatePath(path))
        if index is None and before:
            index = before - 1  # unknown: the subtitle added last before this one (the one being shown)
        if index is None or before is None:
            log.info("Service: other version added: %s", basename(path))
            return
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.waitForAbort(0.2):
                return
            try:
                if len(self.player.getAvailableSubtitleStreams()) > before:
                    break
            except RuntimeError:
                return
        self.player.setSubtitleStream(index)
        log.info("Service: other version available in the subtitle list: %s", basename(path))

    def _stream_count(self):
        try:
            return len(self.player.getAvailableSubtitleStreams())
        except RuntimeError:
            return None

    def check_pending_named(self):
        """Kodi loaded its renamed copy ("<video>.fr"): add SubTranslate's well-named one and show it."""
        pending = self.pending_named
        if not pending:
            return False
        count = self._stream_count()
        before = pending.get("before")
        if count is not None and before is not None and count <= before and time.time() < pending["until"]:
            return False  # Kodi has not added its copy yet
        self.pending_named = None
        try:
            if not (self.player.isPlayingVideo() and self.player.getPlayingFile() == pending.get("video")):
                return False
        except RuntimeError:
            return False
        loaded_path, loaded_at = getattr(self, "last_loaded", (None, 0))
        if pending["path"] == loaded_path and time.time() - loaded_at < NAMED_TIMEOUT + 60:
            # The service has just loaded this very file (end of a translation): no second copy in the list.
            log.info("Service: named copy already in the list: %s", basename(pending["path"]))
            return True
        if pending.get("alternate"):
            # Kodi shows the subtitle added last, and adds them in order: the other version first.
            self.player.setSubtitles(xbmcvfs.translatePath(pending["alternate"]))
        self.player.setSubtitles(xbmcvfs.translatePath(pending["path"]))
        log.info("Service: named copy loaded: %s", basename(pending["path"]))
        return True

    def check_pending_alternate(self):
        if not self.pending_alternate or time.time() < self.pending_alternate[0]:
            return
        _, video, path = self.pending_alternate
        self.pending_alternate = None
        try:
            if self.player.isPlayingVideo() and self.player.getPlayingFile() == video:
                self._add_alternate(path)
        except RuntimeError:
            pass

    # -- results lost by Kodi's subtitle window (0.33.0) -----------------------------
    def check_search_again(self, now=None):
        """A switch of the results (Context Cards on / off, display) changed the list: the search is run again
        in the subtitle window, as when the user selects SubTranslate (0.39.0~beta2, user request)."""
        if self.search_again_at is None or (now or time.time()) < self.search_again_at:
            return False
        self.search_again_at = None
        if not xbmc.getCondVisibility("Window.IsActive(10153)"):
            return False
        log.info("Service: the results are shown again (a switch of the results was used)")
        return self._select_subtranslate()

    def check_results_shown(self, now=None):
        """Kodi's subtitle window sometimes shows an empty list although SubTranslate gave it results (its
        list is bound in the drawing loop, and results arriving at the wrong moment are lost; seen with
        results from memory, given in 0.3 s). A moment after a search, if the window is open with an
        empty list, the search is run again once, as the user would do by selecting SubTranslate."""
        import json

        from .subtitle_module import SHOWN_PROPERTY

        raw = home_window().getProperty(SHOWN_PROPERTY)
        if not raw:
            return False
        now = now or time.time()
        try:
            given = json.loads(raw)
            age = now - float(given.get("at", 0))
        except (ValueError, TypeError, AttributeError):
            home_window().clearProperty(SHOWN_PROPERTY)
            return False
        if age < RESULTS_CHECK_DELAY:
            return False
        home_window().clearProperty(SHOWN_PROPERTY)  # once per search
        if age > RESULTS_CHECK_DELAY + 10 or not xbmc.getCondVisibility("Window.IsActive(10153)"):
            return False
        try:
            shown = int(xbmc.getInfoLabel("Container(120).NumItems") or 0)
        except ValueError:
            return False
        if shown:
            return False
        log.info("Service: the subtitle window shows no result although %s were given: searching again",
                 given.get("count"))
        return self._select_subtranslate()

    def pair_tracks(self, payload):
        """0.40.9~beta1 (user request): bilingual without translation from the text tracks of a stream, made in the
        background (reading a whole track takes a while); loaded by ``check_pending_pair`` when ready."""
        import threading

        from . import pairing

        video, target, audio = payload.get("video"), payload.get("target"), payload.get("audio")
        if not video or not target or not audio:
            return
        settings = Settings()

        def work():
            path = None
            try:
                position = int(self.player.getTime() * 1000) if self.player.isPlayingVideo() else 0
            except Exception:
                position = 0
            try:
                path = pairing.pair_with_tracks(settings, video, target, audio, finder.current_media(),
                                                finder.embedded_tracks(video), should_stop=self.abortRequested,
                                                position_ms=position)
            except Exception:
                log.exception("Bilingual from the tracks")
            self.pending_pair = (video, path)

        thread = threading.Thread(target=work, name="SubTranslate pair")
        thread.daemon = True
        thread.start()

    def check_pending_pair(self):
        pending, self.pending_pair = self.pending_pair, None
        if pending is None:
            return False
        video, path = pending
        if self._playing_file() != video:
            return False
        if not path:
            notify(tr(33513), time_ms=7000, in_box=True)
            return False
        self.player.setSubtitles(xbmcvfs.translatePath(path))
        from . import context_cards

        if context_cards.enabled(self.settings) and self.settings.cards_auto:
            self.cards_now(quiet=True)  # like a pair chosen in the window: it gets its Context Cards
        return True

    def _select_subtranslate(self):
        """Search again in Kodi's subtitle window, as when the user selects SubTranslate in its list of services.
        0.40.8~beta3 (user report: sometimes the first service of the list, another add-on, was searched instead):
        SubTranslate's line is found and focused by its position, never "the line that has the focus"; when it
        cannot be found, nothing is selected."""
        try:
            count = int(xbmc.getInfoLabel("Container(150).NumItems") or 0)
        except ValueError:
            count = 0
        for index in range(count):
            if xbmc.getInfoLabel("Container(150).ListItemAbsolute(%d).Label" % index) == ADDON_NAME:
                xbmc.executebuiltin("SetFocus(150,%d,absolute)" % index)
                xbmc.executebuiltin("Action(Select)")
                return True
        log.info("Service: SubTranslate not found in the list of services (%d), the results are not refreshed",
                 count)
        return False

    # -- automatic mode -----------------------------------------------------------
    def _busy(self):
        return self.current is not None and not self.current.finished

    def _has_target_subtitle(self, target):
        """The video already has a subtitle in the target language (forced tracks, which only cover the
        parts in another language, do not count)."""
        streams = None
        players = jsonrpc("Player.GetActivePlayers") or []
        for player in players:
            if player.get("type") == "video":
                props = jsonrpc("Player.GetProperties", playerid=player.get("playerid"), properties=["subtitles"])
                if isinstance(props, dict) and "subtitles" in props:
                    streams = props.get("subtitles") or []
        if streams is not None:
            for stream in streams:
                name = (stream.get("name") or "").lower()
                forced = stream.get("isforced") or "forced" in name or "forc\u00e9" in name
                if not forced and languages.same_language(languages.normalize(stream.get("language") or ""), target):
                    return True
            return False
        try:
            names = self.player.getAvailableSubtitleStreams()
        except RuntimeError:
            return False
        return any(languages.same_language(languages.normalize(s), target) for s in names)

    def auto_check(self):
        """Automatic mode at playback start; True if something started."""
        settings = self.settings
        if self._busy() or not self.player.isPlayingVideo():
            return False
        if self.auto_play_at is None or time.time() < self.auto_play_at:
            return False
        self.auto_play_at = None
        target = settings.resolve_target()
        if self._has_target_subtitle(target):
            return False
        pointless = self._auto_pointless()
        if pointless:  # 2026-12-10: no subtitle can exist for it: nothing searched, nothing said
            log.info("Service: automatic mode not run (%s)", pointless)
            return False
        return self._auto_choose(target, finder.playing_video())

    def _auto_pointless(self):
        """2026-12-10: the kind of video no subtitle site has: YouTube, live TV or a live stream (no length)."""
        try:
            path = (self._playing_file() or "").lower()
        except Exception:  # noqa: BLE001
            path = ""
        if any(mark in path for mark in AUTO_SKIP_PATHS):
            return "a video of YouTube"
        if path.startswith("pvr://"):
            return "live TV"
        try:
            if self.player.isPlayingVideo() and not self.player.getTotalTime():
                return "a live stream"
        except (RuntimeError, AttributeError, TypeError):
            pass
        return ""

    def _auto_choose(self, target, video):
        """Best subtitle, in this order: an online one in the target language of the same version (loaded
        as is), a text track of the video (always in sync), an online one of the same version to
        translate. Up to ``AUTO_TRIES`` downloads each; nothing loaded unsuitable: a notification says so."""
        settings = self.settings
        self.usage.add(video, a="auto")
        self.auto_fetched = {}  # 2026-12-10: (provider, ref) -> path: a file downloaded once per run
        self.auto_english = None  # 2026-12-10: the extra search in English for a timing reference, once per run
        self.auto_unsynced = 0  # 2026-12-16: other versions refused: their timing not confirmed...
        self.auto_reference = False  # ... though a reference of the video's timing was there
        self.auto_alignment = None
        audio = audio_language(target)
        media = finder.current_media()
        outcome = online.search(settings, media, target, audio) if settings.online_enabled else None
        from .. import hearing

        # 0.40.9~beta2 (user request): hearing impaired last (or first), as the setting says
        results = hearing.order([r for r in online.right_title(outcome.all_results if outcome else [])
                                 if _suitable(r, media)],
                                hearing.mode_of(settings))
        direct = [r for r in results if languages.same_language(r.language, target)]
        for result in direct[:AUTO_TRIES]:
            path = self._auto_fetch(result, media)
            if path:
                self.player.setSubtitles(xbmcvfs.translatePath(path))
                # 2026-12-02 (user report: "auto" alone in the usage statistics): what the automatic mode did
                self.usage.add(video, a="asis", src=result.provider, lang=result.language)
                if settings.notify:  # how it was obtained: same version, loaded as is
                    notify(tr(32972, lang_name(target), self._origin(result)), time_ms=7000, in_box=True)
                return True
        if self._auto_embedded(target, video, audio):
            return True
        # 2026-12-10 (user request): a subtitle in your language of another version, put in sync on the video's
        # track or on a subtitle of its own version, comes before the translation of that one
        if self._auto_close_version(outcome, media, target, video, synced_only=True):
            return True
        for result in [r for r in results if not languages.same_language(r.language, target)][:AUTO_TRIES]:
            path = self._auto_fetch(result, media)
            if path:
                log.info("Service: %s will be translated", self._origin(result))
                self.usage.add(video, a="translate", src=result.provider,  # 2026-12-02: what auto did
                               lang="%s-%s" % (result.language or "", target))
                self.start({"src": path, "target": target, "video": video, "origin": self._origin(result),
                            "release": result.release,
                            "auto_message": tr(32974, lang_name(result.language), lang_name(target),
                                               self._origin(result))}, auto=True)
                return True
        if self._auto_close_version(outcome, media, target, video):
            return True
        log.info("Service: automatic mode found no suitable subtitle (%s)",
                 outcome.no_result_message() if outcome else "online search off")
        self.usage.add(video, err="auto_none")  # 2026-12-02: the automatic mode found nothing
        # 2026-12-10: a video not recognised (a channel, a clip): nothing could be found, not said
        if not settings.online_enabled or (media is not None and (media.title or media.show or media.imdb
                                                                  or media.tmdb or media.tvdb)):
            notify(tr(32970), time_ms=8000, in_box=True)
        return False

    def _auto_fetch(self, result, media):
        """A result downloaded once per run of the automatic mode (the reference of a sync is not downloaded
        twice: the daily quota of some sources)."""
        cache = getattr(self, "auto_fetched", None)
        if cache is None:
            cache = self.auto_fetched = {}
        key = (result.provider, result.ref)
        if key not in cache:
            cache[key] = online.fetch(self.settings, result.provider, result.ref, result.language, result.release,
                                      media)
        return cache[key]

    def _auto_close_version(self, outcome, media, target, video, synced_only=False):
        """2026-12-10 (user decision, Graylog: subtitles of other versions only, the first cause of failure): in the
        last resort, a subtitle of another version from the same source (WEB with WEB...): yours loaded as is, else
        one translated; a message says how to synchronise it by ear if it is out of sync.
        2026-12-16 (user request: too strict): also another version of any source whose name says this very video
        (``online.loose_version``), only when its timing is confirmed on a reference of the video (a track, the
        index of a track, a subtitle of the video's own version): never one that does not match."""
        settings = self.settings
        from .. import hearing

        # ours: never a subtitle of another title (``tier``)
        found = [r for r in (outcome.all_results if outcome else []) if not _suitable(r, media) and not r.tier]
        close = [r for r in found if online.close_version(r, media)]
        loose = sorted([r for r in found if online.loose_version(r, media)], key=lambda r: online.closeness(r, media))
        if not close and not loose:
            return False
        mode = hearing.mode_of(settings)
        close, loose = hearing.order(close, mode), hearing.order(loose, mode)

        def mine(items):
            return [r for r in items if languages.same_language(r.language, target)]

        def others(items):
            return [r for r in items if not languages.same_language(r.language, target)]

        # yours of the same source (in sync or, in the last pass, as it is), yours of any source in sync (first
        # pass only: the same answer the second time), then the other languages
        direct = [(r, False) for r in mine(close)[:AUTO_TRIES]]
        if synced_only:
            direct += [(r, True) for r in mine(loose)[:AUTO_TRIES]]
        for result, strict in direct:
            path = self._auto_fetch(result, media)
            if not path:
                continue
            label = online.close_label(result, media)
            path, synced = self._close_sync(path, outcome, media, video, target, strict=strict)
            if (synced_only or strict) and not synced:
                if strict:
                    self.auto_unsynced += 1
                continue  # the translation of the video's own version comes first
            self.player.setSubtitles(xbmcvfs.translatePath(path))
            self.usage.add(video, a="asis", src=result.provider, lang=result.language, subsrc=result.release,
                           closever=(synced[0] if synced else "1") + ("-any" if strict else ""))
            self.last_as_is = {"video": video, "src": xbmcvfs.translatePath(path), "lang": result.language,
                               "target": target, "origin": self._origin(result)}
            self.last_choice = "as_is"
            log.info("Service: automatic mode: subtitle of another version (%s) loaded: %s", label, result.release)
            if synced and synced[0] == "track":
                notify(tr(CLOSE_SYNCED_TRACK, label, synced[1]) + self._shift(), time_ms=8000, in_box=True)
            elif synced:
                notify(tr(CLOSE_SYNCED_LANG, label, lang_name(synced[1])) + self._shift(), time_ms=8000,
                       in_box=True)
            else:
                notify(tr(CLOSE_VERSION, label), time_ms=8000, in_box=True)
            return True
        if synced_only:
            return False
        for result, strict in [(r, False) for r in others(close)[:AUTO_TRIES]] + \
                [(r, True) for r in others(loose)[:AUTO_TRIES]]:
            path = self._auto_fetch(result, media)
            if not path:
                continue
            label = online.close_label(result, media)
            path, synced = self._close_sync(path, outcome, media, video, target, strict=strict)
            if strict and not synced:
                self.auto_unsynced += 1
                continue
            log.info("Service: automatic mode: subtitle of another version (%s) to translate: %s", label,
                     result.release)
            self.usage.add(video, a="translate", src=result.provider, lang="%s-%s" % (result.language or "und", target),
                           subsrc=result.release, closever=(synced[0] if synced else "1") + ("-any" if strict else ""))
            if synced and synced[0] == "track":
                message = tr(CLOSE_SYNCED_TRACK_TRANSLATED, lang_name(result.language), label, synced[1],
                             lang_name(target)) + self._shift()
            elif synced:
                message = tr(CLOSE_SYNCED_LANG_TRANSLATED, lang_name(result.language), label, lang_name(synced[1]),
                             lang_name(target)) + self._shift()
            else:
                message = tr(CLOSE_VERSION_TRANSLATED, lang_name(result.language), label, lang_name(target))
            self.start({"src": path, "target": target, "video": video, "origin": self._origin(result),
                        "release": result.release, "lang": result.language or "",
                        "auto_message": message}, auto=True)
            return True
        return False

    def _close_sync(self, path, outcome, media, video, target=None, strict=False):
        """2026-12-10 (user request): a subtitle of another version put in sync before it is shown or translated:
        on a text track of the video (when it may be read), else on a subtitle of the video's own version in another
        language (the lines start at the same moments whatever the language; sources without a daily quota first).
        Returns ``(path, ("track", number) or ("lang", language) or None)``: the corrected copy, or the file as it
        was when nothing matched (another edit of the video). 2026-12-16 (user request): a stream whose tracks are
        not read: on the index of its track (the start times of its lines on the whole video, a few requests);
        ``strict`` (another source): a better match asked (``LOOSE_SCORE``)."""
        from .. import formats
        from ..subtitle import compose_srt
        from . import resync

        minimum = LOOSE_SCORE if strict else 0.0
        try:
            cues = formats.parse_any(read_text(path))
        except Exception:  # noqa: BLE001
            return path, None
        found = None
        try:
            whole = resync.allowed(self.settings, video)
            aligned = resync.align(self.settings, video, cues) if whole else \
                resync.align_index(self.settings, video, cues)
            if aligned and aligned[0].score >= minimum:
                found = (aligned[0], ("track", int(aligned[1])))
            elif whole or resync.index_allowed(self.settings, video):
                self.auto_reference = getattr(self, "auto_reference", False) or bool(resync.index_reference(video))
        except Exception:  # noqa: BLE001 - never the automatic mode
            log.info("Sync of another version: track not used", exc_info=True)
        if found is None:
            found = self._close_sync_on(outcome.all_results if outcome else [], cues, media, minimum)
        if found is None and target:
            # 2026-12-10 (user decision): the video's own version is most often subtitled in English (a Korean show
            # and the like): searched once more in English when it was not among the languages searched
            audio = audio_language(target)
            if "en" not in online.search_languages(self.settings, target, audio):
                try:
                    extra = getattr(self, "auto_english", None)
                    if extra is None:  # once per run of the automatic mode
                        extra = self.auto_english = online.search(self.settings, media, target, audio, langs=["en"])
                    found = self._close_sync_on(extra.all_results, cues, media, minimum)
                except Exception:  # noqa: BLE001 - never the automatic mode
                    log.info("Sync of another version: English not searched", exc_info=True)
        if found is None:
            log.info("Sync of another version: nothing matched, the subtitle is kept as it is")
            return path, None
        alignment, how = found
        self.auto_alignment = alignment
        if not alignment.shifted:
            return path, how
        folder = "special://temp/subtranslate/synced/"
        ensure_dir(folder)
        synced_path = folder + os.path.splitext(basename(path))[0] + ".srt"
        write_text(synced_path, compose_srt(resync.apply(cues, alignment)))
        return synced_path, how

    def _shift(self):
        """2026-12-16 (user request): " (shift of +2.5 s, speed corrected)" after the message of a subtitle put in
        sync by the automatic mode ("" when it was not moved)."""
        from . import pairing

        alignment = getattr(self, "auto_alignment", None)
        return pairing._shift_text(alignment) if alignment is not None else ""

    def _close_sync_on(self, results, cues, media, minimum=0.0):
        """``(alignment, ("lang", language))`` of ``cues`` on a subtitle of the video's own version among
        ``results`` (any language; sources with a daily quota last), or None."""
        from .. import formats, sync

        refs = [r for r in online.right_title(results) if _suitable(r, media)]
        refs.sort(key=lambda r: r.provider in QUOTA_PROVIDERS)  # a download that costs nothing first
        for ref in refs[:CLOSE_SYNC_TRIES]:
            try:
                ref_path = self._auto_fetch(ref, media)
                if not ref_path:
                    continue
                alignment = sync.estimate(formats.parse_any(read_text(ref_path)), cues)
            except Exception:  # noqa: BLE001
                log.info("Sync of another version: reference not used", exc_info=True)
                continue
            log.info("Sync of another version on %s (%s): %r", ref.release, ref.language, alignment)
            self.auto_reference = True
            if alignment.usable and alignment.score >= minimum:
                return alignment, ("lang", ref.language)
        return None

    def _origin(self, result):
        return online.origin_label(self.settings.provider(result.provider).name, result.release, result.language)

    def _auto_embedded(self, target, video, audio):
        """Translate a text subtitle track of the video (not forced, not in the target language; the
        source languages first): the part being watched first for a stream."""
        from .. import embedded

        tracks = [t for t in finder.embedded_tracks(video) if not t.forced
                  and not (t.language and languages.same_language(t.language, target))]
        if not tracks:
            return False
        sources = online.source_languages(self.settings, target, audio)

        def rank(track):
            return next((i for i, l in enumerate(sources) if track.language and languages.same_language(l, track.language)),
                        len(sources))

        from .. import hearing

        track = hearing.tracks_order(sorted(tracks, key=rank), hearing.mode_of(self.settings))[0]
        try:
            position = int(self.player.getTime() * 1000)
        except Exception:
            position = 0
        try:
            path, rest, _ = finder.extract_embedded(video, track, position, first_part=True,
                                                    should_stop=self.abortRequested,
                                                    deadline=time.time() + AUTO_EMBEDDED_DEADLINE)
        except (embedded.NotQuick, Exception) as err:
            log.info("Service: embedded track %s not used: %s", track.number, err)
            return False
        if not path:
            return False
        from .subtitle_module import embedded_origin

        log.info("Service: embedded track %s will be translated", track.number)
        self.usage.add(video, a="track", src="track",  # 2026-12-02: what the automatic mode did
                       lang="%s-%s" % (track.language or "", target))
        self.start({"src": path, "target": target, "video": video, "origin": embedded_origin(track),
                    "release": os.path.splitext(basename(video.split("?")[0]))[0], "embedded": rest,
                    "auto_message": tr(32973, lang_name(track.language) if track.language else tr(32966),
                                       lang_name(target))}, auto=True)
        return True

    # -- main loop ------------------------------------------------------------------
    def run(self):
        log.info("Service started")
        try:
            from .. import features
            from . import voiceover

            voiceover.restore_kodi_sound()  # feature/lektor 0.5.4: Kodi stopped during a voice-over
            if not features.SPOKEN or not voiceover.enabled():  # a build without the voice-over, or turned off
                voiceover.passthrough_restore()
            if features.SPOKEN:
                voiceover.refresh_quota()  # 2026-12-02: free allowance and characters used (a new month too)
        except Exception:  # noqa: BLE001
            log.exception("Voice-over: Kodi's sound settings not put back")
        try:
            while not self.abortRequested():
                if self.superseded():
                    log.info("Service: a newer Opensubtitles and more service is running, this one stops")
                    self.on_playback_stopped()  # its cards, its message box, its pause panel
                    return
                worked = self.step()
                self.check_stop_due()
                self.check_results_shown()
                self.check_search_again()
                self.check_audio_change()
                self.check_ear()
                self.check_resume()
                self.check_cards()
                self.check_usage()
                self.check_voiceover()
                self.check_pending_pair()
                if not worked:
                    self.check_pending_named()
                    self.check_pending_alternate()
                    self.presearch_check()
                    self.auto_check()
                if self.waitForAbort(0.05 if worked else 0.5):
                    break
        finally:
            active = self.current
            if active is not None and not active.finished and not active.cancelled:
                self._abandon(active, keep=True)  # 0.39.2~beta17: Kodi closes before the end
            if not self.superseded():  # the newer service keeps its "ready"
                home_window().clearProperty(SERVICE_PROPERTY)
                home_window().clearProperty(OWNER_PROPERTY)
            log.info("Service stopped")


RESUME_AFTER_REOPEN = 3.0  # feature/lektor 0.6.1: seconds: a video reopened by Kodi earlier than this starts again
VOICE_EVERY = 5  # feature/lektor: seconds between two looks at the voice-over (lines of a translation running)
USAGE_EVERY = 10  # 0.40.7~beta1: seconds between two looks at where the video is (usage statistics)
RESUME_FILE = "resume.json"


def _resume_records():
    """{video: {"src", "target", "origin", "release", "at"}} of translations left before their end."""
    try:
        with open(os.path.join(PROFILE_DIR, RESUME_FILE), encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (IOError, OSError, ValueError):
        return {}


def _save_resume(records):
    keep = {v: r for v, r in records.items() if time.time() - r.get("at", 0) <= RESUME_HOURS * 3600}
    try:
        ensure_dir(PROFILE_DIR)
        with open(os.path.join(PROFILE_DIR, RESUME_FILE), "w", encoding="utf-8") as handle:
            json.dump(keep, handle)
    except (IOError, OSError) as err:
        log.info("Service: unfinished translations not kept (%s)", err)


def ear_result_message(points):
    """"Subtitles moved (+2.5 s)." and whether the speed was adjusted, and why not (0.40.5~beta3, user request)."""
    from . import resync

    alignment, speed = resync.ear_outcome(points)
    text = tr(33450, alignment.offset / 1000.0)
    if speed == "corrected":
        percent = (alignment.ratio - 1.0) * 100.0
        text += " " + tr(33490 if percent > 0 else 33491, percent)
    elif speed in ("same", "close", "far"):
        text += " " + tr({"same": 33492, "close": 33493, "far": 33494}[speed])
    return text


def _names_key(names):
    return json.dumps(names.to_dict(), sort_keys=True) if hasattr(names, "to_dict") else None


def _same_text(text, path):
    try:
        return text_hash(text) == text_hash(encoding.decode(read_bytes(path))[0])
    except Exception:
        return False


def _kodi_copy(name):
    """The stream shown is Kodi's copy of a subtitle chosen in its window: named after the video, so only
    "(External)" (in the interface language) is left, or a name Kodi made (TempSubtitle...)."""
    label = xbmc.getLocalizedString(21602) or "(External)"
    bare = (name or "").replace(label, "").replace("(External)", "").strip()
    return (label in (name or "") or "(External)" in (name or "")) and (not bare or bare.lower().startswith(
        ("tempsubtitle", "subtitle")))


def _from_video_track(src):
    """The subtitle was read from a track of the video file (``finder.EMBEDDED_FOLDER``)."""
    return str(src or "").startswith(finder.EMBEDDED_FOLDER) or "/subtranslate/embedded/" in str(src or "")


def _read_track(video, track):
    """Cues of a whole text track of the video (in the cards' thread). 0.40.9~beta2 (user request): for a stream, an
    online subtitle with the same timing is used when there is one (seconds instead of reading the whole track)."""
    from . import pairing

    data = pairing.stored_data()
    results = (data.get("results") or []) if data.get("video") == video else []
    settings = Settings()
    _, cues = pairing.track_cues(settings, video, track, results, finder.current_media())
    if cues and settings.remove_sdh:  # 0.40.9~beta2 (user request): the copy with the cards is cleaned
        from .. import sdh

        cues = sdh.clean(cues)
    return cues


def run():
    from . import variant

    if variant.blocked():  # feature/lektor: the VoiceOver variant while SubTranslate is enabled
        variant.warn()
        return
    Service().run()
