# -*- coding: utf-8 -*-
"""Anonymous usage statistics (0.40.5~beta4, user request).

One request per video where SubTranslate did something, to a small file of the repository site; the web server
logs it and the owner's Graylog counts it. Only what was used: the actions (as is, translation, bilingual pair,
Context Cards, sync by ear...), the services, the source of the subtitle, the languages, the display. Never a
title, a file name, an identifier of the video, a key or any text. The setting "Send usage statistics"
(Advanced, on by default) turns it off. A request that fails is forgotten; it never slows anything down.
"""
import logging
import random
import threading
import time

log = logging.getLogger("subtranslate")

URL = "https://repo-mcfly.lexik.net/stats/use.txt"
USED = ("a", "cards", "ear", "eng", "lang", "err", "vo")  # a video is sent when SubTranslate did one of these
SUBTITLE_ACTIONS = ("asis", "pair", "translate", "bitrans", "track")  # each one shows another subtitle
NAMES = ("eng", "cai", "engset", "custhost")  # service names: one spelling ("Gemini", "gemini" -> "gemini")
SEQ_MAX = 10
LANGS_MAX = 5
ID_FILE = "install.json"
TIMEOUT = 5


_PRIVATE_SUFFIXES = (".local", ".lan", ".home", ".internal", ".localdomain", ".home.arpa", ".intranet", ".corp")


def custom_host(url):
    """2026-12-02 (user request: which service the "OpenAI-compatible" one is): the host name of its address, and
    nothing else (no scheme, port, path, query or user name). A server at home or on a private network (an IP
    address of a private range, localhost, a name without a dot, .local, .lan...) is only ``private``: never the
    user's own address. Empty when there is no address."""
    import ipaddress

    try:
        from urllib.parse import urlsplit
    except ImportError:  # pragma: no cover - Python 2
        from urlparse import urlsplit
    url = (url or "").strip()
    if not url:
        return ""
    try:
        host = (urlsplit(url if "//" in url else "//" + url).hostname or "").strip(".").lower()
    except ValueError:
        return ""
    if not host:
        return ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host or host == "localhost" or host.endswith(_PRIVATE_SUFFIXES):
            return "private"
        return host[:100]
    return "private" if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved) else "ip"


def enabled(settings):
    from .. import features

    return features.USAGE_STATS and bool(getattr(settings, "usage_stats", True))


def query(fields):
    """The query string of ``fields`` (empty values left out; lists joined by commas)."""
    from urllib.parse import urlencode

    from .. import __version__

    items = [("v", __version__)]
    for key in sorted(fields):
        value = fields[key]
        if isinstance(value, (list, tuple, set)):
            value = ",".join(sorted(str(v) for v in value if v))
        if value not in (None, "", False):
            items.append((key, "1" if value is True else str(value)))
    items.append(("r", "%08x" % random.getrandbits(32)))  # never served from a cache
    return urlencode(items)


def _get(url):
    from ..http import HttpClient

    HttpClient(timeout=TIMEOUT).get(url, headers={"Accept": "text/plain"})


def install_id():
    """0.40.7~beta1 (user request): a random identifier made once for this installation, to count the devices
    that come back (an IP changes and is shared); nothing about the device or the person."""
    import json
    import os
    import uuid

    from .common import PROFILE_DIR, ensure_dir

    path = os.path.join(PROFILE_DIR, ID_FILE)
    try:
        with open(path) as handle:
            value = json.load(handle).get("id")
        if isinstance(value, str) and len(value) == 16 and value.isalnum():
            return value
    except (IOError, OSError, ValueError, AttributeError):
        pass
    value = uuid.uuid4().hex[:16]
    try:
        ensure_dir(PROFILE_DIR)
        with open(path, "w") as handle:
            json.dump({"id": value}, handle)
    except (IOError, OSError):
        pass
    return value


PLATFORMS = (("android", "System.Platform.Android"), ("windows", "System.Platform.Windows"),
             ("tvos", "System.Platform.TVOS"), ("ios", "System.Platform.IOS"), ("osx", "System.Platform.OSX"),
             ("webos", "System.Platform.WebOS"), ("linux", "System.Platform.Linux"))
_DEVICE = {}


def device():
    """0.40.7~beta3 (user request, phase 3): the kind of device, to compare errors and memory by platform: the
    system, Kodi's main version, 32 or 64 bits, the memory of the device in GB (rounded). Computed once."""
    if _DEVICE:
        return dict(_DEVICE)
    import re
    import struct

    import xbmc

    from .common import _proc_values

    info = {"bits": str(struct.calcsize("P") * 8)}
    for name, condition in PLATFORMS:
        try:
            if xbmc.getCondVisibility(condition):
                info["plat"] = name
                break
        except Exception:
            pass
    match = re.match(r"\s*(\d+)", xbmc.getInfoLabel("System.BuildVersion") or "")
    if match:
        info["kv"] = match.group(1)
    total = _proc_values("/proc/meminfo", ("MemTotal",)).get("MemTotal")
    if not total:
        found = re.search(r"(\d+)\s*MB", xbmc.getInfoLabel("System.Memory(total)") or "")
        total = int(found.group(1)) if found else None
    if total:
        info["memgb"] = str(max(1, int(round(total / 1024.0))))
    _DEVICE.update(info)
    return dict(info)


def send_choice(on, wait=False):
    """0.40.7~beta2 (user request: how many devices turned the statistics off): one message when the setting is
    turned off ("optout") or on again ("optin"), with only the version and the identifier; nothing after."""
    from .. import features

    if not features.USAGE_STATS:
        return None
    return send(None, {"optin" if on else "optout": True}, wait=wait, force=True)


def send(settings, fields, wait=False, force=False):
    """Send ``fields`` in the background (``wait``: in this thread, for the tests)."""
    if not fields or not (force or enabled(settings)):
        return None
    try:
        fields = dict(fields, id=install_id())
        if not force:  # the "off" / "on" message carries nothing else
            fields = dict(device(), **fields)
    except Exception:  # never disturb anything
        pass
    url = "%s?%s" % (URL, query(fields))

    def work():
        try:
            _get(url)
        except Exception as err:  # never disturb anything
            log.debug("Usage statistics not sent: %s", err)
    if wait:
        work()
    else:
        thread = threading.Thread(target=work, name="SubTranslate stats")
        thread.daemon = True
        thread.start()
    return url


class VideoUsage(object):
    """What SubTranslate did for the video being played, sent once when it stops.

    0.40.7~beta1 (user request: judge how each function is used): how long the video was watched (pauses left
    out), how long after SubTranslate's first action, its length, where it stopped and whether it ended, the
    actions in their order, how many times the subtitle changed, every language pair, and the settings changed
    during playback. ``clock`` is replaced by the tests."""

    clock = staticmethod(time.time)

    def __init__(self):
        self._reset(None)

    def _reset(self, video):
        self.video, self.fields, self.seq, self.langs, self.loads = video, {}, [], [], 0
        self.counts = {}  # 0.40.7~beta2: cpause, ears, earx
        self.changes, self.watched, self.since, self.mark = set(), 0.0, None, None
        self.position = self.length = None

    def start(self, video, length=None):
        """0.40.6~beta2 (user's test: nothing sent for an automatic bilingual video): what was noted for this
        video before Kodi said it started (Kodi's automatic download runs first) is kept."""
        if self.video and video and self.video != video:
            self._reset(video)
        self.video = video or self.video
        self.since = self.clock()
        if length:
            self.length = length

    def pause(self):
        if self.since is not None:
            self.watched += max(0.0, self.clock() - self.since)
            self.since = None

    def resume(self):
        if self.since is None and self.video:
            self.since = self.clock()

    def where(self, position, length=None):
        """Where the video is (seconds), told by the service now and then."""
        if position is not None and position >= 0:
            self.position = position
        if length:
            self.length = length

    def count(self, key, n=1):
        """0.40.7~beta2: one more of ``key`` for this video (pause panels opened, sync by ear tries...)."""
        if self.video:
            self.counts[key] = self.counts.get(key, 0) + n

    def at_least(self, key, value):
        """0.40.7~beta2: keep the highest ``value`` seen (cards shown so far)."""
        if self.video and value > int(self.fields.get(key) or 0):
            self.fields[key] = str(value)

    def changed(self, what):
        """A setting changed during playback: "disp" (single / bilingual, layout), "cards" (on / off), "target"."""
        if self.video:
            self.changes.add(what)

    def _watched_now(self):
        return self.watched + (max(0.0, self.clock() - self.since) if self.since is not None else 0.0)

    def add(self, video, **fields):
        if video and self.video and video != self.video:
            return  # another video: ignored
        if video and not self.video:
            self.video = video
        for key, value in fields.items():
            if key == "a":
                for action in (value if isinstance(value, (list, set, tuple)) else [value]):
                    if not action:
                        continue
                    self.fields.setdefault("a", set()).add(action)
                    if not self.seq or self.seq[-1] != action:
                        self.seq.append(action)
                    if action in SUBTITLE_ACTIONS:
                        self.loads += 1
            elif value not in (None, ""):
                if key in NAMES:
                    value = str(value).strip().lower().replace(" ", "-")
                if key == "lang" and value not in self.langs:
                    self.langs.append(value)
                self.fields[key] = value
        if self.mark is None and any(self.fields.get(key) for key in USED):
            self.mark = self._watched_now()

    def summary(self, ended=False):
        """The fields to send: what was noted, plus the times and the changes."""
        fields = dict(self.fields)
        watched = self._watched_now()
        fields["watch"] = str(int(round(watched / 60.0)))
        if self.mark is not None:
            fields["stwatch"] = str(int(round(max(0.0, watched - self.mark) / 60.0)))
        if self.length:
            fields["vlen"] = str(int(round(self.length / 60.0)))
            if self.position is not None:
                percent = min(100, int(round(self.position * 100.0 / self.length)))
                fields["pct"] = str(percent)
                ended = ended or percent >= 95
        if ended:
            fields["end"] = True
        if self.seq:
            fields["seq"] = ".".join(self.seq[:SEQ_MAX])
        fields["nchg"] = str(max(0, self.loads - 1))
        if len(self.langs) > 1:
            fields["langs"] = ",".join(self.langs[:LANGS_MAX])
        if self.changes:
            fields["chg"] = set(self.changes)
        for key, value in self.counts.items():
            fields[key] = str(value)
        return fields

    def flush(self, settings, ended=False):
        used = any(self.fields.get(key) for key in USED)
        fields = self.summary(ended) if used else {}
        self._reset(None)
        if not used:  # 0.40.6~beta2: the cards or a translation alone count too
            log.debug("Usage statistics: nothing used for this video")
            return None
        url = send(settings, fields)
        if url:  # 0.40.6~beta2: what was sent, in the log (codes only: never a title or a file name)
            log.info("Usage statistics sent: %s", ", ".join("%s=%s" % (key, ",".join(sorted(value))
                                                                      if isinstance(value, set) else value)
                                                            for key, value in sorted(fields.items())))
        return url
