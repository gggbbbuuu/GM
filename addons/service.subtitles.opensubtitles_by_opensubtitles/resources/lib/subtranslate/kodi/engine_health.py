# -*- coding: utf-8 -*-
"""Memory of the translation services that are unavailable for a while (0.24.0).

A service that fails is set aside, so that the next translations start directly with the
next one instead of waiting on it again:

- too many requests: 10 minutes (Google limiting the connection: 15 minutes);
- quota reached: until tomorrow;
- key refused or wrong setting (model, address): until the settings of the service change;
- no answer from the service: 2 minutes.

Temporary failures (too many requests, no answer) set it aside only after a number of failures in a
row (setting "service_failures", 2 by default, 0.29.0); a refused key, a quota or a wrong setting at
once. One success (or a successful "Test connection") puts the service back at once. When every
service is set aside, they are all tried anyway.
"""
import datetime
import hashlib
import json
import logging
import os
import re
import time

from .. import engines
from ..http import NetworkError
from . import common

log = logging.getLogger("subtranslate")

_FILE = "services_health.json"
RATE_LIMIT_MINUTES = 10
GOOGLE_BLOCKED_MINUTES = 15
NETWORK_MINUTES = 2


def _path():
    return os.path.join(common.PROFILE_DIR, _FILE)


def _load():
    try:
        with open(_path(), encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data):
    try:
        if not os.path.isdir(common.PROFILE_DIR):
            os.makedirs(common.PROFILE_DIR)
        with open(_path(), "w", encoding="utf-8") as handle:
            json.dump(data, handle)
    except OSError as err:
        log.debug("Cannot save the state of the translation services: %s", err)


def fingerprint(config):
    """Short digest of a service's settings (key, model, address): never the key itself."""
    text = json.dumps(config or {}, sort_keys=True, default=str)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def _tomorrow(now):
    day = datetime.datetime.fromtimestamp(now).date() + datetime.timedelta(days=1)
    return time.mktime(day.timetuple()) + 300


def pause_for(err, now=None):
    """``(until, reason)`` for an error, or None when the service should not be set aside."""
    now = now or time.time()
    code = "network" if isinstance(err, NetworkError) else getattr(err, "code", None)
    if isinstance(err, (engines.AuthError, engines.ConfigError)):
        return None, code  # until the settings change
    if isinstance(err, engines.QuotaError):
        return _tomorrow(now), code
    if code == "google_blocked":
        return now + GOOGLE_BLOCKED_MINUTES * 60, code
    if isinstance(err, engines.RateLimitError):
        return now + RATE_LIMIT_MINUTES * 60, code
    if code in ("network", "local_unreachable"):
        return now + NETWORK_MINUTES * 60, code
    return False


TEMPORARY = ("rate_limit", "google_blocked", "network", "local_unreachable")


def record_failure(service_id, config, err, now=None, threshold=1):
    """Remember a failure. A temporary one sets the service aside after ``threshold`` in a row."""
    pause = pause_for(err, now)
    if pause is False:
        return
    until, reason = pause
    data = _load()
    entry = data.get(service_id) or {}
    if reason in TEMPORARY and threshold > 1:
        failures = int(entry.get("failures", 0)) + 1
        if failures < threshold:
            data[service_id] = {"failures": failures, "config": fingerprint(config)}  # not set aside yet
            _save(data)
            log.info("%s failed (%s), %d of %d in a row", service_id, reason, failures, threshold)
            return
    data[service_id] = {"until": until, "reason": reason, "config": fingerprint(config)}
    _save(data)
    log.info("%s set aside (%s)%s", service_id, reason,
             "" if until is None else " until %s" % time.strftime("%H:%M", time.localtime(until)))


def record_success(service_id):
    data = _load()
    if service_id in data:
        data.pop(service_id)
        _save(data)
        log.info("%s available again", service_id)


def paused(service_id, config, now=None, data=None):
    """``(until, reason)`` while the service is set aside (``until`` None: until its settings change),
    else None."""
    entry = (data if data is not None else _load()).get(service_id)
    if not entry or "reason" not in entry:  # only failures counted, not set aside yet
        return None
    if entry.get("config") != fingerprint(config):
        return None  # the settings changed: try again
    until = entry.get("until")
    if until is not None and (now or time.time()) >= until:
        return None
    return until, entry.get("reason")


def filter_chain(service_ids, configs, now=None):
    """The services that are not set aside (all of them when every one is)."""
    data = _load()
    available = [sid for sid in service_ids if not paused(sid, configs.get(sid), now, data)]
    return available or list(service_ids)


TAKES_OVER = 33790  # "%s takes over: %s, %s" (new service, failed service, reason)
PAUSED_UNTIL = 33791  # "%s takes over: %s paused until %s"


def event_handler(settings, notify_switch=None):
    """``on_event`` of the translator: remembers failures and successes; ``notify_switch(failed_name,
    error, new_name)`` is called once when another service takes over."""
    failed = {}

    def handle(kind, engine, error):
        service_id = getattr(engine, "id", "")
        if service_id not in engines.catalog.BY_ID:
            return
        if kind == "failed":
            record_failure(service_id, settings.engine_configs.get(service_id), error,
                           threshold=getattr(settings, "service_failures", 1))
            failed.setdefault(engines.catalog.short_name(engine), error)
        elif kind == "ok":
            record_success(service_id)
            if notify_switch and failed:
                name, error = next(iter(failed.items()))
                if name != engines.catalog.short_name(engine):
                    notify_switch(name, error, engines.catalog.short_name(engine))
                failed.clear()

    return handle


REASONS = {"auth_error": 33061, "quota_error": 33062, "rate_limit": 33063, "google_blocked": 33063,
           "network": 33064, "local_unreachable": 33064, "config_error": 33065}


def error_code(err):
    """0.40.7~beta4: the short code of an error ("quota_error", "network"...), for the usage statistics."""
    if isinstance(err, NetworkError):
        return "network"
    return getattr(err, "code", None) or "failed"


OVERLOADED = 32859  # "service overloaded"


def reason_text(err_or_code):
    """Short localized reason: "key refused", "quota reached"..."""
    code = err_or_code if isinstance(err_or_code, str) or err_or_code is None else (
        "network" if isinstance(err_or_code, NetworkError) else getattr(err_or_code, "code", None))
    # 2026-12-10 (user report: Gemini HTTP 503 said "too many requests"): an error of the server is not a limit of
    # the user, it is said as such (the engines keep it as "rate_limit": retried and set aside the same way)
    if code == "rate_limit" and re.search(r"HTTP 5\d\d", str(err_or_code)):
        return common.tr(OVERLOADED)
    return common.tr(REASONS.get(code, 33066))


def notifier(settings):
    """Notification "Groq unavailable (quota reached): Google takes over" (when notifications are on)."""
    def show(failed_name, error, new_name):
        # 0.40.7~beta4 (user request, replaces 0.40.2~beta1's log only): the service that takes over is said, in
        # the box during playback
        import logging

        # 2026-12-08 (user report: cut by the box): the service taking over first, short names
        text = common.tr(TAKES_OVER, new_name, failed_name, reason_text(error))
        logging.getLogger("subtranslate").info(text)
        common.notify(text, time_ms=6000, in_box=True)
    return show


def set_aside(settings, now=None):
    """``[(service_id, until, reason)]`` of the enabled services set aside now, by priority (0.29.0)."""
    now = now or time.time()
    data = _load()
    out = []
    for service_id in engines.catalog.order(getattr(settings, "priorities", {})):
        entry = paused(service_id, settings.engine_configs.get(service_id), now, data)
        if entry is not None and (settings.enabled.get(service_id) or service_id in settings.chosen()):
            out.append((service_id, entry[0], entry[1]))
    return out


def until_text(until, now=None):
    """"until 15:42", "until tomorrow 00:05", "until its settings change"."""
    if until is None:
        return common.tr(33205)
    now = now or time.time()
    when = time.strftime("%H:%M", time.localtime(until))
    if time.localtime(until)[:3] != time.localtime(now)[:3]:
        return common.tr(33211, when)
    return common.tr(33209, when)


def put_back(service_id):
    """Back in the chain now (and its failures in a row forgotten)."""
    data = _load()
    if data.pop(service_id, None) is not None:
        _save(data)
        log.info("%s put back by the user", service_id)
