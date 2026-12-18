# -*- coding: utf-8 -*-
"""Messages during playback in a small box of the add-on (0.37.0~beta10, beta11, beta14).

Some skins (Arctic Zephyr Rounded) hide Kodi's notifications during playback. The box is a dialog of the add-on
(``resources/skins/Default/1080i/subtranslate-toast.xml``) drawn by Kodi whatever the skin. Its text is a window
property; it closes by itself after its time (``tick`` from the service's loop). Only the service shows it (a dialog
of the subtitle window's script would close with the script): the other scripts send their messages to the service.

beta14 (user report: the box "takes the focus", the remote does nothing until it is closed): Kodi treats every
Python dialog as modal (``WindowXMLDialog::IsModalDialog`` returns true, even opened with ``show()``), so the keys
go to the box, not to the video; only the keys Kodi handles everywhere (play/pause, stop, volume...) still work.
The box now gives the other keys back: it closes at once and sends the same button again through Kodi's keymaps
(JSON-RPC ``Input.ButtonEvent``, checked in Kodi 20), so a key does in the video what it always does. A button
without a known name: the usual action of the full-screen video is sent instead.
"""
import json
import logging
import threading
import time

log = logging.getLogger("subtranslate")

XML = "subtranslate-toast.xml"

# Keys Kodi handles even when a modal dialog is shown (``CApplication::OnAction``): not sent again.
GLOBAL_ACTIONS = frozenset((12, 13, 14, 15, 18, 68, 77, 78, 79, 88, 89, 91, 199, 229))
SELECT_ACTIONS = frozenset((7,))  # OK (select): kept by a box waiting for OK (0.39.2~beta9)
BACK_ACTIONS = frozenset((9, 10, 92))  # Back: a box waiting for OK is cancelled (0.39.2~beta18)
QUEUE_SIZE = 3  # 0.40.2~beta1: messages kept while the box cannot be shown...
QUEUE_AGE = 120  # ... for this many seconds at most
REOPEN_AFTER = 0.6  # seconds: a box waiting for OK comes back after another key went to the video
MOUSE_ACTIONS = frozenset(range(100, 108)) | frozenset((90,))
KEY_VKEY = 0xF000
MODIFIERS = 0x0FFF0000
# Button codes -> names of Kodi's keymaps (from Kodi's XBMC_keytable.cpp and IRTranslator.cpp).
KEYBOARD = {
    8: 'backspace', 9: 'tab', 13: 'return', 27: 'escape', 32: 'space', 33: 'exclaim', 34: 'doublequote',
    35: 'hash', 36: 'dollar', 37: 'percent', 38: 'ampersand', 39: 'quote', 40: 'leftbracket', 41: 'rightbracket',
    42: 'asterisk', 43: 'plus', 44: 'comma', 45: 'minus', 46: 'period', 47: 'forwardslash', 48: 'zero', 49: 'one',
    50: 'two', 51: 'three', 52: 'four', 53: 'five', 54: 'six', 55: 'seven', 56: 'eight', 57: 'nine', 58: 'colon',
    59: 'semicolon', 60: 'lessthan', 61: 'equals', 62: 'greaterthan', 63: 'questionmark', 64: 'at', 65: 'a',
    66: 'b', 67: 'c', 68: 'd', 69: 'e', 70: 'f', 71: 'g', 72: 'h', 73: 'i', 74: 'j', 75: 'k', 76: 'l', 77: 'm',
    78: 'n', 79: 'o', 80: 'p', 81: 'q', 82: 'r', 83: 's', 84: 't', 85: 'u', 86: 'v', 87: 'w', 88: 'x', 89: 'y',
    90: 'z', 91: 'opensquarebracket', 92: 'backslash', 93: 'closesquarebracket', 94: 'caret', 95: 'underline',
    96: 'leftquote', 97: 'numpaddivide', 98: 'numpadtimes', 99: 'numpadminus', 100: 'numpadplus', 101: 'enter',
    102: 'numpadperiod', 112: 'numpadzero', 113: 'numpadone', 114: 'numpadtwo', 115: 'numpadthree',
    116: 'numpadfour', 117: 'numpadfive', 118: 'numpadsix', 119: 'numpadseven', 120: 'numpadeight',
    121: 'numpadnine', 123: 'openbrace', 124: 'pipe', 126: 'tilde', 128: 'up', 129: 'down', 130: 'left',
    131: 'right', 132: 'pageup', 133: 'pagedown', 134: 'insert', 135: 'delete', 136: 'home', 137: 'end',
    144: 'f1', 145: 'f2', 146: 'f3', 147: 'f4', 148: 'f5', 149: 'f6', 150: 'f7', 151: 'f8', 152: 'f9', 153: 'f10',
    154: 'f11', 155: 'f12', 156: 'f13', 157: 'f14', 158: 'f15', 176: 'browser_back', 177: 'browser_forward',
    178: 'browser_refresh', 179: 'browser_stop', 180: 'browser_search', 181: 'browser_favorites',
    182: 'browser_home', 183: 'volume_mute', 184: 'volume_down', 185: 'volume_up', 186: 'next_track',
    187: 'prev_track', 188: 'stop', 189: 'play_pause', 190: 'launch_mail', 191: 'launch_media_select',
    192: 'launch_app1_pc_icon', 193: 'launch_app2_pc_icon', 194: 'launch_file_browser',
    195: 'launch_media_center', 196: 'rewind', 197: 'fastforward', 198: 'record', 208: 'leftctrl',
    209: 'rightctrl', 210: 'leftshift', 211: 'rightshift', 212: 'leftalt', 214: 'leftwindows',
    215: 'rightwindows', 216: 'menu', 217: 'capslock', 218: 'numlock', 219: 'printscreen', 220: 'scrolllock',
    221: 'pause', 222: 'power', 223: 'sleep', 224: 'guide', 225: 'settings', 226: 'info', 227: 'red',
    228: 'green', 229: 'yellow', 230: 'blue', 231: 'zoom', 232: 'text', 233: 'favorites', 234: 'homepage',
    235: 'config', 236: 'epg', 237: 'subtitle', 238: 'ok', 239: 'language', 240: 'channel_up',
    241: 'channel_down', 242: 'select', 243: 'eject', 244: 'phone', 245: 'shuffle', 246: 'previous', 247: 'next',
    248: 'power2', 249: 'setup', 250: 'recall_last', 251: 'list', 252: 'dvd', 253: 'tv', 254: 'radio',
    255: 'audio', 256: 'video', 257: 'camera', 258: 'tuner', 259: 'pvr', 260: 'fullscreen', 261: 'title_menu',
    262: 'audio_mode', 263: 'launch_presentation', 264: 'launch_messenger', 265: 'brightness_up',
    266: 'brightness_down', 267: 'again', 268: 'channel', 269: 'exit', 270: 'context_menu', 271: 'time',
    272: 'reload', 273: 'video_default', 274: 'angle', 275: 'goto', 276: 'cable', 277: 'option',
    278: 'frame_back', 279: 'frame_forward', 280: 'properties', 281: 'mp3'}
REMOTE = {
    6: 'mypictures', 7: 'myvideo', 9: 'mymusic', 11: 'select', 22: 'enter', 24: 'livetv', 37: 'start', 40: 'star',
    41: 'hash', 44: 'subtitle', 45: 'language', 49: 'mytv', 50: 'guide', 101: 'recordedtv', 166: 'up',
    167: 'down', 168: 'right', 169: 'left', 192: 'mute', 195: 'info', 196: 'power', 198: 'nine', 199: 'eight',
    200: 'seven', 201: 'six', 202: 'five', 203: 'four', 204: 'three', 205: 'two', 206: 'one', 207: 'zero',
    208: 'volumeplus', 209: 'volumeminus', 210: 'channelplus', 211: 'channelminus', 213: 'display', 216: 'back',
    221: 'skipminus', 223: 'skipplus', 224: 'stop', 226: 'reverse', 227: 'forward', 229: 'title', 230: 'pause',
    232: 'record', 234: 'play', 235: 'eject', 236: 'contentsmenu', 237: 'rootmenu', 238: 'topmenu',
    239: 'dvdmenu', 240: 'print', 241: 'favorites', 242: 'last', 246: 'epgsearch', 247: 'menu', 248: 'liveradio',
    249: 'clear', 250: 'teletext', 251: 'red', 252: 'green', 253: 'yellow', 254: 'blue', 255: 'playlist'}
# A button without a name: what the full-screen video does with it in Kodi's default keymaps.
VIDEO_ACTIONS = {1: "stepback", 2: "stepforward", 3: "chapterorbigstepforward", 4: "chapterorbigstepback",
                 7: "osd", 10: "back", 11: "info", 92: "back", 117: "contextmenu"}


def button_event(code):
    """``(keymap, button)`` for ``Input.ButtonEvent``, or None."""
    if code & MODIFIERS:
        return None  # ctrl / shift / long press: no name for ButtonEvent
    if code & KEY_VKEY == KEY_VKEY:
        name = KEYBOARD.get(code & 0xFF)
        return ("KB", name) if name else None
    if 0 < code < 256:
        name = REMOTE.get(code)
        return ("R1", name) if name else None
    return None


def _jsonrpc(method, **params):
    import xbmc

    return xbmc.executeJSONRPC(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}))


def give_back(action_id, code):
    """Send a key the box received to the video. Returns what was sent (for the log and the tests)."""
    if action_id in GLOBAL_ACTIONS or action_id in MOUSE_ACTIONS:
        return None
    button = button_event(code)
    if button:
        _jsonrpc("Input.ButtonEvent", keymap=button[0], button=button[1])
        return button
    name = VIDEO_ACTIONS.get(action_id)
    if name:
        _jsonrpc("Input.ExecuteAction", action=name)
        return ("action", name)
    return None


def _dialog_base():
    import xbmcgui

    return getattr(xbmcgui, "WindowXMLDialog", object)


class ToastDialog(_dialog_base()):
    """The box; keys are given back to the video (beta14)."""

    def __new__(cls, *args, **kwargs):
        base = _dialog_base()
        if base.__new__ is object.__new__:  # a plain Python class (tests)
            return object.__new__(cls)
        return base.__new__(cls, *args)

    def __init__(self, *args, **kwargs):
        self.xml = args[0] if args else ""
        self.owner = kwargs.pop("owner", None)

    def onAction(self, action):
        try:
            action_id, code = action.getId(), action.getButtonCode()
        except Exception:
            return
        if action_id in GLOBAL_ACTIONS or action_id in MOUSE_ACTIONS:
            return  # done by Kodi already: the box stays
        owner = self.owner
        capture = getattr(owner, "capture", None)
        if capture is not None and action_id in SELECT_ACTIONS:  # 0.39.2~beta9: OK kept (sync by ear)
            try:
                capture()  # before closing: the service sees the point, not a box closed without OK
            except Exception:
                log.exception("Message box: OK")
            owner.close()
            return
        if capture is not None and action_id in BACK_ACTIONS:  # 0.39.2~beta18 (user request): Back cancels
            owner.cancelled = True
            owner.close()
            log.info("Message box: waiting for OK, cancelled")
            return
        if capture is not None:  # beta18: another key goes to the video, the box comes back a moment later
            owner.close(keep_waiting=True)
        elif owner is not None:
            owner.close()  # at once (no closing animation: Kodi would drop the key meanwhile)
        sent = give_back(action_id, code)
        log.info("Message box: key %d (button %d) given back to the video: %s", action_id, code, sent)


class Toast(object):
    def __init__(self):
        self.dialog = None
        self.until = None
        self.capture = None  # 0.39.2~beta9: called when OK is pressed while the box is shown
        self.waiting = None  # beta18: (text, on_ok, until, reopen_at) of a box waiting for OK, hidden for a moment
        self.cancelled = False  # beta18: Back pressed on a box waiting for OK
        self.can_show = None  # 0.40.1~beta1: a box waiting for OK comes back only when this says so (player alone)
        self.pending = []  # 0.40.2~beta1: [text, seconds, at] of messages waiting for the box
        # 0.40.4~beta8: the thread that shows the box (the service's). Kodi gives a dialog's keys to the thread that
        # created it: a message from another thread (a translation running beside) waits for that thread.
        self.home_thread = None
        # 0.40.4~beta9 (user request: a box asking for something comes first): True while a sync by ear goes on,
        # even between its steps; the other messages then wait (or are dropped, the progress).
        self.hold = None
        # 2026-12-08 (Graylog: Kodi crashed twice on Windows while a video closed with the Context Cards being made):
        # once Kodi says the video stops, the box is not touched until the player has closed (the service unfreezes it)
        self.frozen = False

    def wait_ok(self, text, on_ok, seconds, now=None):
        """The box waits for OK (sync by ear): ``on_ok()`` is called when it is pressed; any other key is given
        back to the video and closes it. Other messages wait meanwhile (dropped)."""
        now = now or time.time()
        # 0.40.4~beta8 (user's log): a new wait replaces one left from before (else the box was never shown again)
        self.capture, self.cancelled, self.waiting = None, False, None
        shown = self.say(text, seconds, now, interactive=True)
        self.capture = on_ok if shown else None
        self.waiting = [text, on_ok, now + seconds, None] if shown else None
        return shown

    def update(self, text):
        """The text of a box waiting for OK changed (sync by ear: another line proposed)."""
        if self.waiting is not None:
            self.waiting[0] = text
        if self.dialog is not None:
            try:
                self.dialog.setProperty("text", text)
            except Exception:
                pass

    @property
    def waits_ok(self):
        """A box waits for OK (shown, or hidden for a moment by another key)."""
        return self.capture is not None or self.waiting is not None

    def held(self):
        try:
            return bool(self.hold is not None and self.hold())
        except Exception:
            return False

    def say(self, text, seconds=6, now=None, interactive=False):
        from .common import ADDON_PATH

        now = now or time.time()
        if self.frozen:
            return False  # the video is closing: nothing shown (the messages of this video are not kept)
        if not interactive and self.held():
            log.info("Message box: a sync by ear goes on, message not shown now: %s", text)
            return False
        if self.home_thread is not None and threading.current_thread() is not self.home_thread:
            return self.queue(text, seconds, now)  # shown by the service's thread (``tick``)
        if self.waits_ok and (self.dialog is not None or self.waiting is not None):
            log.info("Message box: waiting for OK, message not shown: %s", text)
            return False
        try:
            if self.dialog is None:
                self.dialog = ToastDialog(XML, ADDON_PATH, "Default", "1080i", owner=self)
                self.dialog.setProperty("text", text)
                self.dialog.show()
            else:
                self.dialog.setProperty("text", text)
            self.until = now + seconds if seconds else None
            return True
        except Exception as err:
            log.info("Message box not shown (%s)", err)
            self.dialog = None
            return False

    def queue(self, text, seconds, now=None):
        """0.40.2~beta1: a message kept until the box can be shown (the last ``QUEUE_SIZE``, ``QUEUE_AGE`` s)."""
        now = now or time.time()
        self.pending = [p for p in self.pending if p[0] != text][-(QUEUE_SIZE - 1):] + [[text, seconds, now]]
        log.info("Message box: message kept for later: %s", text)
        return True

    def _show_pending(self, now):
        while self.pending:
            text, seconds, at = self.pending.pop(0)
            if now - at <= QUEUE_AGE:
                self.say(text, seconds or 6, now)
                return True
        return False

    def tick(self, now=None):
        if self.frozen:
            return
        now = now or time.time()
        if self.pending and self.dialog is None and self.waiting is None and not self.held() and \
                (self.can_show is None or self.can_show()):
            if self._show_pending(now):
                return
        waiting = self.waiting
        if waiting is not None and self.dialog is None and waiting[3] is not None and now >= waiting[3]:
            if self.can_show is not None and not self.can_show():  # a menu over the video: later
                waiting[3] = now + REOPEN_AFTER
                return
            text, on_ok, until, _ = waiting
            self.waiting = None
            if now < until:  # beta18: back after the key given to the video
                self.wait_ok(text, on_ok, until - now, now)
            return
        if self.dialog is not None and self.until is not None and now >= self.until:
            self.close()

    def close(self, keep_waiting=False):
        self.capture = None
        if keep_waiting and self.waiting is not None:
            self.waiting[3] = time.time() + REOPEN_AFTER
        else:
            self.waiting = None
        if self.dialog is not None:
            dialog, self.dialog, self.until = self.dialog, None, None
            try:
                dialog.close()
            except Exception:
                pass


TOAST = Toast()
