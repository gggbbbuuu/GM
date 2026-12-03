# -*- coding: utf-8 -*-
"""Context Cards in Kodi (0.37.0): settings, AI service, background generation, files given to Kodi."""
import logging
import os
import threading
import time

import xbmc

from .. import context_cards, engines, features
from .common import PROFILE_DIR

log = logging.getLogger("subtranslate")

AI_SECTIONS = ("ai_free", "ai_quota", "ai_paid", "ai_local")


def enabled(settings):
    return bool(features.CONTEXT_CARDS and getattr(settings, "cards_enabled", False))


def options(settings):
    return context_cards.Options(settings.cards_level, settings.cards_density, settings.cards_kinds)


def card_style(settings):
    return context_cards.CardStyle(settings.cards_position, settings.cards_size, settings.cards_opacity,
                                   settings.cards_seconds, getattr(settings, "cards_display", "card"))


def store():
    return context_cards.Store(os.path.join(PROFILE_DIR, "cards"))


def explain_language(settings, target):
    """Language of the explanations (0.37.0~beta18): the one chosen for the cards, else the translation's."""
    chosen = getattr(settings, "cards_language", "auto")
    return chosen if chosen and chosen != "auto" else target


def lookup(settings, cues, source, target):
    """Cards already made for this subtitle (None when there are none, or the function is off)."""
    if not enabled(settings) or not cues:
        return None
    target = explain_language(settings, target)
    try:
        return store().get(context_cards.cache_key(cues, source, target, options(settings)))
    except Exception:
        log.exception("Context Cards: cache")
        return None


def cached(settings, cues, source, target):
    """True when the cards of this subtitle are already made."""
    return lookup(settings, cues, source, target) is not None


def ai_services(settings):
    """Ids of the AI services to ask, in order (the next one takes over when one fails).

    "Automatic": the AI services of the translation chain. Otherwise (0.37.0~beta15, user request) the one chosen
    for the cards, then the backup one, then - when "Then the other services, by priority" is on - the other
    enabled and configured AI services, by priority."""
    def is_ai(sid):
        service = engines.catalog.get(sid)
        return service is not None and service.section in AI_SECTIONS

    picked = []
    for sid in (settings.cards_service, getattr(settings, "cards_backup", "none")):
        if sid and sid not in ("auto", "none") and sid not in picked and is_ai(sid) and settings.configured(sid):
            picked.append(sid)
    if settings.cards_service in ("auto", "", None) or not picked:
        chain = [sid for sid in settings.service_order() if is_ai(sid)]
        return picked + [sid for sid in chain if sid not in picked] if picked else chain
    if not getattr(settings, "other_services", True):
        return picked
    others = [sid for sid in engines.catalog.order(settings.priorities)
              if is_ai(sid) and sid not in picked and settings.configured(sid)]
    return picked + others


def make_engine(service_id, config):
    from .common import watch_model

    return watch_model(engines.create(service_id, config))


def media_text(media):
    from ..engines.llm import describe_media

    return describe_media(media) if media else ""


class Worker(threading.Thread):
    """Makes the cards of one subtitle in the background; ``result`` / ``error`` when done."""

    def __init__(self, settings, cues, source, target, video, kind, extra=None, media=None):
        threading.Thread.__init__(self, name="SubTranslate cards")
        self.daemon = True
        self.settings = settings
        self.cues = cues
        self.source = source
        self.target = target
        self.video = video
        self.kind = kind  # "translation" or "as_is"
        self.extra = extra or {}
        self.media = media or {}
        self.result = None
        self.error = None
        self.engine_name = ""
        self.created_at = time.time()  # 0.40.7~beta2: how long the cards took (usage statistics)
        # 0.40.7~beta4 (user request): messages for the box, shown by the service (the AI asked, the one that takes
        # over); whether another AI took over; why none could make them
        self.notices = []
        self.switched = False
        self.error_code = None
        self.failure_text = None
        self.cancelled = False
        # Progress (0.37.0~beta3): parts asked so far, their durations, a wait for a busy service.
        self.part = 0
        self.total = 0
        self.part_started = None
        self.part_times = []
        self.busy_until = None
        # Shown before the end (beta12): made from ``start_ms`` (the playback position), ``partial`` cards
        # covering ``covered`` (from_ms, to_ms), ``version`` counting them; ``applied`` set by the service.
        self.start_ms = None
        self.partial = None
        self.covered = None
        self.version = 0
        self.shown_version = 0
        self.shown_at = 0
        self.applied = None
        self.kodi_index = None  # beta22: Kodi's stream of the subtitle with the cards
        self.wrong_language = []  # "Groq (allam-2-7b)": AI services that explained in the film's language

    def _partial(self, cards, covered):
        if not self.cancelled:
            self.partial, self.covered = list(cards), covered
            self.version += 1

    def _progress(self, event, index=0, total=0, seconds=0):
        now = time.time()
        if event == "part":
            if self.part_started is not None and index > self.part:
                self.part_times.append(now - self.part_started)
            self.part, self.total, self.part_started, self.busy_until = index, total, now, None
        elif event == "busy":
            self.busy_until = now + seconds
        elif event == "done":
            self.part, self.total = total, total

    def status(self, now=None):
        """``(percent, part, total, seconds_per_part, minutes_left, busy_seconds)``."""
        now = now or time.time()
        if not self.total:
            return 0, 0, 0, 0, 0, 0
        times = list(self.part_times)
        if self.part_started is not None and self.busy_until is None:
            current = now - self.part_started
            if not times or current > max(times):  # the part being answered already takes longer
                times.append(current)
        per_part = sum(times) / len(times) if times else 0
        left = max(0, self.total - self.part - (0.5 if self.part_started else 0))
        busy = int(self.busy_until - now) if self.busy_until and self.busy_until > now else 0
        minutes = int(round((per_part * left + busy) / 60.0))
        return int(100 * self.part / self.total), self.part + 1, self.total, int(per_part), minutes, busy

    def stop(self):
        """Playback stopped (0.37.0~beta2): no new request; a wait for a busy service ends at once. The
        request being answered finishes (it cannot be interrupted) and its answer is dropped."""
        self.cancelled = True

    def _sleep(self, seconds):
        import time

        end = time.time() + seconds
        while not self.cancelled and time.time() < end:
            time.sleep(min(0.5, max(0.0, end - time.time())))

    def _keep_parts(self, cards_store, by_video, key, found, done, ranges):
        """The parts made so far (0.39.2~beta17), known for this video (0.40.2~beta2: for another subtitle)."""
        first = not cards_store.get_partial(key)
        cards_store.put_partial(key, found, done, ranges)
        if first:
            cards_store.remember(by_video, key)

    def _reuse(self, cards_store, by_video, key):
        """0.39.2~beta2 (user request): another subtitle of this video, in the same language, already has its
        cards (same explanation language and content settings): they are placed on this one by their quotes,
        without asking the AI, when most of them are found again."""
        for other in cards_store.made_for(by_video):
            if other == key:
                continue
            cards = cards_store.get(other)
            partial = None if cards else cards_store.get_partial(other)  # 0.40.2~beta2: half made too
            if partial:
                cards = partial["cards"]
            if not cards:
                continue
            placed, share, shift = context_cards.remap(cards, self.cues, with_shift=True)
            log.info("Context Cards: %d of %d card(s) found again in this subtitle (%d%%%s)", len(placed),
                     len(cards), int(share * 100), ", parts made" if partial else "")
            if share >= context_cards.REUSE_SHARE:
                if partial:  # the parts made, moved: only the others are asked
                    return {"cards": placed, "ranges": [(s + shift, e + shift) for s, e in partial["ranges"]]}
                return placed
        return None

    def run(self):
        from .common import add_usage

        if callable(self.cues):  # a track of the video, read here (0.37.0~beta5): may take a while
            try:
                self.cues = self.cues()
            except Exception as err:
                log.info("Context Cards: cannot read the subtitle (%s)", err)
                self.error = getattr(err, "code", None)  # "no_vo": no original version found (0.39.2~beta3)
                self.cues = None
            if not self.cues or self.cancelled:
                self.error = self.error or "unreadable"
                return
        opts = options(self.settings)
        key = context_cards.cache_key(self.cues, self.source, self.target, opts)
        cards_store = store()
        by_video = context_cards.video_key(self.video, self.source, self.target, opts)
        cached = cards_store.get(key)
        if cached is not None:  # made before: no AI needed (0.37.0~beta4)
            self.engine_name = "cache"
            self.result = cached
            cards_store.remember(by_video, key)
            return
        reused = self._reuse(cards_store, by_video, key)
        moved_parts = None
        if isinstance(reused, dict):  # 0.40.2~beta2: parts made for another subtitle: the rest is asked
            moved_parts, reused = reused, None
        if reused is not None:  # 0.39.2~beta2: made for another subtitle of this video
            self.engine_name = "cache"
            cards_store.put(key, reused, "reused")
            cards_store.remember(by_video, key)
            self.result = reused
            return
        ids = ai_services(self.settings)
        if not ids:
            self.error = "no_ai"
            return
        from . import engine_health
        from .common import tr

        # 0.40.7~beta4 (user request): an AI that failed is set aside for a while, as for the translation
        ids = engine_health.filter_chain(ids, self.settings.engine_configs)
        last_error = failed_name = None
        for sid in ids:
            if self.cancelled:
                return
            engine = make_engine(sid, self.settings.engine_configs.get(sid))
            self.engine_name = getattr(engine, "name", sid)
            if failed_name is None:
                self.notices.append(tr(33499, self.engine_name))
            else:
                self.notices.append(tr(33056, failed_name, engine_health.reason_text(last_error), self.engine_name))
                self.switched = True
            self.part, self.total, self.part_started, self.part_times = 0, 0, None, []
            self.partial, self.covered = None, None  # another AI service: starts again
            try:
                synopsis = self.media.get("plot") if self.settings.send_media_info else None
                resume = cards_store.get_partial(key) or moved_parts  # 0.39.2~beta17: parts made before
                if resume:
                    log.info("Context Cards: continued (%d part(s), %d card(s) made before)", len(resume.get("done") or resume.get("ranges") or []),
                             len(resume["cards"]))
                cards, sent = context_cards.generate(
                    engine.complete, self.cues, self.source, self.target, opts,
                    media=media_text(self.media) if self.settings.send_media_info else None,
                    synopsis=synopsis, should_stop=lambda: self.cancelled, sleep=self._sleep,
                    progress=self._progress, start_ms=self.start_ms, on_chunk=self._partial, resume=resume,
                    on_part=lambda done, found, ranges: self._keep_parts(cards_store, by_video, key, found, done,
                                                                         ranges))
            except Exception as err:  # key refused, quota...: the next AI service
                if self.cancelled:
                    return
                log.info("Context Cards: %s failed (%s)", sid, err)
                last_error, failed_name = err, getattr(engine, "name", sid)
                if not isinstance(err, context_cards.WrongLanguageError):
                    try:
                        engine_health.record_failure(sid, self.settings.engine_configs.get(sid), err,
                                                     threshold=getattr(self.settings, "service_failures", 1))
                    except Exception:
                        log.exception("Context Cards: %s not set aside", sid)
                if isinstance(err, context_cards.WrongLanguageError):  # beta16: said even when quiet
                    self.wrong_language.append("%s (%s)" % (engine.name, getattr(engine, "model", "") or "?"))
                continue
            if self.cancelled:
                return
            try:
                engine_health.record_success(sid)
            except Exception:
                pass
            self.engine_name = engine.name
            add_usage({engine.name: sent})
            cards_store.put(key, cards, engine.name)
            cards_store.remember(by_video, key)
            log.info("Context Cards: %d card(s) made with %s", len(cards), engine.name)
            self.result = cards
            return
        self.error = str(last_error or "?")
        self.error_code = engine_health.error_code(last_error) if last_error else "failed"
        self.failure_text = tr(33344, engine_health.reason_text(last_error))


SLOW_PART = 40  # seconds per part: the AI is slow (a film has 4 to 8 parts)
NOTIFY_EVERY = 120  # seconds between two notifications (setting "Every 2 minutes")
PROGRESS_SECONDS = 3  # 0.40.4~beta2 (user request): each progress message shown 3 s
SLOW_SECONDS = 8  # "the AI is slow": a longer sentence to read


def sweep():
    """Nothing to clean any more (beta7: no control is added to Kodi's video window)."""
    return None


def say(settings, text, seconds=6, transient=False):
    """A message of the cards: through ``common.notify`` (the add-on's box during playback, beta11). ``transient``
    (0.40.2~beta1): the progress, not kept for later when the box cannot be shown."""
    from .common import notify

    log.info("Context Cards: message %s", text)
    notify(text, time_ms=int(seconds * 1000) if seconds else 0, transient=transient)


class Progress(object):
    """How the cards are coming (beta7): short messages, "Cards 1/3" ("Fiches 1/3"). Modes: "first" (one message
    when the first part starts), "bar" (at each part), "notify" (every 2 minutes), "off". A message also says once
    when the AI is busy for long or slow.

    0.40.4~beta2 (user request: Kodi's notifications are too intrusive): only in SubTranslate's box over the video,
    whatever the message style, each for ``PROGRESS_SECONDS``; dropped when the box cannot be shown."""

    def __init__(self, mode, now=None, settings=None):
        self.mode = mode if mode in ("first", "bar", "notify", "off") else "first"
        self.settings = settings
        self.last_text = None
        self.last_at = 0
        self.slow_told = False
        self.busy_told = False
        self.done = False

    @staticmethod
    def short(worker, now=None):
        """"Cards 2/4", "Cards..."."""
        from .common import tr

        percent, part, total, per_part, minutes, busy = worker.status(now)
        if not total:
            return tr(33366)
        return tr(33365, min(part, total), total)  # 0.40.2~beta1: no count down of the wait (every second)

    def update(self, worker, now=None):
        if self.mode == "off" or self.done:
            return
        from .common import tr

        now = now or time.time()
        _, _, total, per_part, _, busy = worker.status(now)
        if per_part >= SLOW_PART and not self.slow_told:
            self.slow_told = True
            show_progress(tr(33357, worker.engine_name, per_part), SLOW_SECONDS)
        if not total:
            return  # the first part has not started yet: nothing to count
        text = self.short(worker, now)
        if busy and busy >= 20 and not self.busy_told:  # a long wait for a busy service: said once
            self.busy_told = True
            self._tell(tr(33367, text, busy), now)
            self.last_text = text  # the part is said with it: not again just after
            return
        if self.mode == "first":
            self.done = True
            self._tell(text, now)
        elif self.mode == "bar":  # each new part
            if text != self.last_text:
                self._tell(text, now)
        elif now - self.last_at >= NOTIFY_EVERY:
            self._tell(text, now)

    def _tell(self, text, now):
        self.last_text, self.last_at = text, now
        show_progress(text, PROGRESS_SECONDS)

    def close(self):
        self.done = True


def show_progress(text, seconds):
    """A progress message of the cards in SubTranslate's box over the video, never a Kodi notification
    (0.40.4~beta2, user request); not shown (nor kept) when the box cannot appear now."""
    in_box(text, seconds, keep=False)


def in_box(text, seconds, keep=True):
    """A message of the cards in SubTranslate's box over the video only, never a Kodi notification, whatever the
    message style (0.40.4~beta2 progress; 0.40.4~beta3 "cards ready", user request). ``keep``: when the box cannot
    appear now (a menu over the video), it waits for it; else it is dropped. Nothing when no video plays."""
    from .common import player_alone
    from .toast import TOAST

    try:
        playing = xbmc.Player().isPlayingVideo()
    except Exception:
        playing = False
    if playing and player_alone() and TOAST.say(text, seconds):
        log.info("Context Cards: message in the box: %s", text)
    elif playing and keep:
        TOAST.queue(text, seconds)
    else:
        log.info("Context Cards: message not shown: %s", text)


# Kodi action ids (xbmcgui): actions that resume playback, browse the cards, or scroll the text.
_RESUME_ACTIONS = (7, 12, 79, 229)  # select, pause, play, play/pause
_PREVIOUS, _NEXT = (1,), (2,)  # left, right: the card before / after (beta8)
_KEEP_ACTIONS = (3, 4, 5, 6, 104, 105, 106, 107)  # up, down, page up, page down, wheel: scroll the text


def shown_at(cards, position_ms, seconds, display="card"):
    """The card shown at ``position_ms``, or None: its small card is on screen (the same schedule as the
    subtitle), or (0.38.0~beta1, star) its marked line is, or ended less than ``STAR_GRACE_MS`` ago."""
    if display in ("card", "both"):
        for start, end, card in context_cards.schedule(cards or [], seconds):
            if start <= position_ms <= end:
                return card
    if display in ("star", "both"):
        marked = [c for c in cards or [] if c.start <= position_ms <= c.end + context_cards.STAR_GRACE_MS]
        if marked:
            return max(marked, key=lambda c: c.start)
    return None


class PausePanel(object):
    """Phase 2 (beta5, beta7, beta8): when the video is paused, a small dialog of the add-on
    (``resources/skins/Default/1080i/subtranslate-cards.xml``) over the top right corner shows the card said last
    (or the first one to come) with its longer explanation; left / right browse every card of the subtitle
    (beta8, user request). Play / pause / OK resume playback, Stop stops, Back closes; it closes on resume."""

    XML = "subtranslate-cards.xml"

    def __init__(self):
        self.dialog = None
        self.closing = False

    @staticmethod
    def start_index(cards, position_ms):
        """The card said last at ``position_ms`` (2 s ahead accepted), else the first one to come."""
        said = [i for i, c in enumerate(cards) if c.start <= position_ms + 2000]
        return said[-1] if said else 0

    @staticmethod
    def page(cards, index, position_ms):
        """``(heading, body)`` of card ``index``: "Card 5/42 - 12:34", the quote in colour, the explanation."""
        from .. import context_cards as cc
        from .common import tr

        card = cards[index]
        heading = tr(33374, index + 1, len(cards), cc.clock(card.start))
        if card.start > position_ms + 2000:
            heading += " %s" % tr(33388)  # still to come
        body = "[COLOR FFFFCC33][B]%s[/B][/COLOR][CR]%s" % (card.quote, card.detail or card.text)
        if card.detail and card.text and card.text not in card.detail:
            body += "[CR][CR][COLOR FFB0B0B0]%s[/COLOR]" % card.text
        return heading, body

    def show(self, cards, position_ms, index=None):
        self.hide()
        cards = sorted(cards or [], key=lambda c: c.start)
        if not cards:
            return False
        if index is None or not 0 <= index < len(cards):
            index = self.start_index(cards, position_ms)
        self.closing = False
        # beta8: the dialog is made and run (doModal) in its own thread. A dialog opened with show() did not get
        # the keys (left / right could not browse), and Kodi gives a dialog's keys to the thread that made it.
        threading.Thread(target=self._run, args=(cards, index, position_ms), name="SubTranslate cards panel").start()
        log.info("Context Cards: pause panel shown (card %d/%d)", index + 1, len(cards))
        return True

    def _run(self, cards, index, position_ms):
        from .common import ADDON_PATH

        try:
            dialog = CardsDialog(self.XML, ADDON_PATH, "Default", "1080i", cards=cards, index=index,
                                 position=position_ms)
            self.dialog = dialog
            if self.closing:  # playback resumed meanwhile
                return
            dialog.doModal()
        except Exception as err:
            log.info("Context Cards: pause panel not shown (%s)", err)
        finally:
            if self.dialog is not None and getattr(self.dialog, "closed", True):
                self.dialog = None

    def hide(self):
        self.closing = True
        if self.dialog is not None:
            try:
                self.dialog.close()
            except Exception:
                pass
            self.dialog = None


def _dialog_base():
    import xbmcgui

    return getattr(xbmcgui, "WindowXMLDialog", object)


class CardsDialog(_dialog_base()):
    """The pause panel: heading (label 10), text (text box 20), keys (label 30)."""

    def __new__(cls, *args, **kwargs):
        base = _dialog_base()
        if base.__new__ is object.__new__:  # a plain Python class (tests)
            return object.__new__(cls)
        return base.__new__(cls, *args)

    def __init__(self, *args, **kwargs):
        self.xml = args[0] if args else ""
        self.cards = kwargs.pop("cards", [])
        self.index = kwargs.pop("index", 0)
        self.position = kwargs.pop("position", 0)
        self.closed = False

    def onInit(self):
        self.refresh()
        try:
            from .common import tr

            self.getControl(30).setLabel(tr(33375))
        except Exception as err:
            log.info("Context Cards: pause panel controls (%s)", err)

    def refresh(self):
        try:
            heading, body = PausePanel.page(self.cards, self.index, self.position)
            self.getControl(10).setLabel("[B]%s[/B]" % heading)
            self.getControl(20).setText(body)
        except Exception as err:
            log.info("Context Cards: pause panel controls (%s)", err)

    def onAction(self, action):
        action_id = action.getId()
        if action_id in _KEEP_ACTIONS:
            return
        if action_id in _PREVIOUS + _NEXT:
            step = -1 if action_id in _PREVIOUS else 1
            self.index = max(0, min(len(self.cards) - 1, self.index + step))
            self.refresh()
            return
        self.close()
        import xbmc

        if action_id in _RESUME_ACTIONS:
            if xbmc.getCondVisibility("Player.Paused"):
                xbmc.Player().pause()  # toggles: playback resumes
        elif action_id == 13:  # stop
            xbmc.Player().stop()

    def close(self):
        self.closed = True
        base = _dialog_base()
        if base is not object:
            base.close(self)
