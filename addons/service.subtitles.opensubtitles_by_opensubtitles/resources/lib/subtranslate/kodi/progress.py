# -*- coding: utf-8 -*-
"""What the translation is doing, for the progress window (0.27.0, user request).

Before the first lines come back, the window shows a waiting line with a seconds counter, then the
request in progress (service, model, lines sent), a wait for the limit of a free offer, a new try, or
a service that failed.
"""
import time

from .common import tr
from . import engine_health


def service_label(engine):
    """"NVIDIA NIM (nemotron-3.5-super-vl-120b-a12b)": the service and its model, when it has one.
    The model is read from the settings (never the ``model`` property: for LM Studio it asks the server)."""
    config = getattr(engine, "config", None) or {}
    saved = (config.get("model") or "").strip()
    if saved.lower() == "auto":
        saved = getattr(engine, "_picked_model", None) or ""  # chosen automatically (0.31.0)
    model = (getattr(engine, "_busy_model", None) or getattr(engine, "_forced_model", None) or saved).strip() \
        or getattr(engine, "default_model", "") or getattr(engine, "_auto_model", "") or ""
    model = model.split("/")[-1] if model else ""
    return "%s (%s)" % (engine.name, model) if model else engine.name


def activity(kind, engine, data, now=None):
    """Activity of a translator event (``Translator.on_event``), or None for the other events."""
    now = now or time.time()
    if kind == "request":
        return {"phase": "request", "service": service_label(engine), "lines": int(data.get("lines") or 0), "at": now}
    if kind == "wait":
        return {"phase": "wait", "service": service_label(engine), "reason": data.get("reason") or "limit",
                "until": now + float(data.get("seconds") or 0)}
    if kind == "failed":
        return {"phase": "failed", "service": service_label(engine), "reason": engine_health.reason_text(data)}
    return None


def lines(done, elapsed, act, now=None):
    """Lines of the progress window: the waiting line until the first lines are translated, then the
    activity (request, wait, failure)."""
    now = now or time.time()
    out = []
    if not done:
        out.append(tr(33150, int(elapsed)))
    act = act or {}
    phase = act.get("phase")
    if phase == "request" and not done:
        out.append(tr(33151, act.get("service", ""), act.get("lines", 0)))
    elif phase == "wait":
        left = int(max(0, act.get("until", now) - now) + 0.99)
        if left > 0:
            out.append(tr(33153 if act.get("reason") == "retry" else 33152, left))
    elif phase == "failed":
        out.append(tr(33154, act.get("service", ""), act.get("reason", "")))
    return out
