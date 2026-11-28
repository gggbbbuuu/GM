# -*- coding: utf-8 -*-
"""Automatic switch-off of fragile sources (``Provider.auto_disable``).

After ``MAX_FAILURES`` failed searches or downloads in a row, the source is
left out of the searches; it is tried again once every ``RETRY_HOURS``. One
success (or a successful "Test connection") brings it back.
"""
import json
import logging
import os
import time

from . import common

log = logging.getLogger("subtranslate")

MAX_FAILURES = 5
RETRY_HOURS = 24
_FILE = "sources_health.json"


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
        log.debug("Cannot save the state of the sources: %s", err)


def state(provider_id):
    """``(failures, disabled_at)`` of a source (``disabled_at`` None when it is in use)."""
    entry = _load().get(provider_id) or {}
    return int(entry.get("failures", 0)), entry.get("disabled_at")


def next_try(provider_id):
    """Time of the next attempt of a switched-off source, or None when it is in use."""
    _, disabled_at = state(provider_id)
    return disabled_at + RETRY_HOURS * 3600 if disabled_at else None


def is_disabled(provider_id, now=None):
    """True while a switched-off source waits for its next attempt."""
    retry = next_try(provider_id)
    return retry is not None and (now or time.time()) < retry


def record(provider_id, ok, max_failures=None):
    """Remember a success or a failure; returns True when the source has just been switched off
    (after ``max_failures`` failures in a row: setting "source_failures", 5 by default, 0.29.0)."""
    data = _load()
    entry = data.get(provider_id) or {}
    if ok:
        if entry:
            data.pop(provider_id, None)
            _save(data)
            log.info("%s works again", provider_id)
        return False
    failures = int(entry.get("failures", 0)) + 1
    entry["failures"] = failures
    switched_off = failures >= (max_failures or MAX_FAILURES)
    newly = switched_off and not entry.get("disabled_at")
    if switched_off:
        entry["disabled_at"] = time.time()  # also after a failed new attempt: wait again
        log.warning("%s switched off after %d failures in a row", provider_id, failures)
    data[provider_id] = entry
    _save(data)
    return newly


def reset(provider_id):
    data = _load()
    if data.pop(provider_id, None) is not None:
        _save(data)


def put_back(provider_id):
    """Back in the searches now (user choice in "Sources set aside", 0.29.0)."""
    data = _load()
    if data.pop(provider_id, None) is not None:
        _save(data)
        log.info("%s put back by the user", provider_id)
