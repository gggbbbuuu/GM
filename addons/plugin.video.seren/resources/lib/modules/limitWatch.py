"""Checks, every few minutes, whether a paused watch service can be tried again or a saved change can be sent.

TMDb Helper's service does this on every poll (about three minutes); Seren's own maintenance cycle runs every 13-17 minutes, so a
service whose daily limit had reset could wait a quarter of an hour for its "working again" notice and its saved changes.

A small thread in the service looks at two small files (the services' pause state and the saved-changes queue), nothing else: no
network, no token. Only when something NEW is waiting does it start ONE plugin interpreter (action limitCheck), as every other job in
Seren does; on the Shield an interpreter costs 5-8 s to start, so nothing is started while there is nothing to do, and a saved change
that cannot be sent (its service is switched off, another account is signed in) starts one once, not every three minutes. It never starts one
while a video plays (the next look after the video does).
"""
import threading
import time

import xbmc

from resources.lib.modules import api_limit, outbox
from resources.lib.modules.globals import g

CHECK_SECONDS = 180  # as TMDb Helper's poll


def work_due(now=None):
    """What could be done now, as a set of markers: a paused service whose pause has run out and that nothing has confirmed yet
    (api_limit.probes_due, without marking it), and each saved change that is waiting for a service that is not paused, whose retry time
    has come and that no sender holds. Empty = nothing."""
    now = time.time() if now is None else now
    found = set()
    for service in api_limit.NAMES:
        state = api_limit.load(service)
        run_out = now >= float(state.get('blocked_until') or 0)
        checked_lately = 0 <= now - float(state.get('probed_at') or 0) < api_limit.PROBE_SECONDS
        active = getattr(g, f"{service}_active", None)  # a service switched off or signed out is never asked (limit_session._probe)
        if state.get('restore_pending') and run_out and not checked_lately and (active is None or active()):
            found.add(('check', service))
    for entry_id, entry in outbox._read()['entries'].items():  # pylint: disable=protected-access
        service = entry.get('service')
        waiting = now >= float(entry.get('retry_at') or 0) and now - float(entry.get('claimed_at') or 0) >= outbox.CLAIM_STALE
        if service in outbox.SERVICES and not api_limit.blocked_until(service) and waiting:
            found.add(('send', entry_id, entry.get('rev')))
    return frozenset(found)


class LimitWatch(threading.Thread):
    def __init__(self):
        super().__init__(name="seren-limit-watch", daemon=True)
        self._stop_event = threading.Event()
        self._last_look = time.time()  # the first look is one interval after the service starts (maintenance runs at start)
        self._seen = frozenset()  # what was due at the last look: only something NEW starts an interpreter

    def stop(self):
        self._stop_event.set()

    def run(self):
        monitor = xbmc.Monitor()
        while not self._stop_event.is_set() and not monitor.abortRequested():
            if monitor.waitForAbort(30):
                break
            if time.time() - self._last_look < CHECK_SECONDS:
                continue
            try:
                self._tick()
            except Exception as e:
                g.log(f"LimitWatch error: {e}", "warning")

    def _tick(self):
        if xbmc.Player().isPlaying():
            return  # looked at again after the video
        self._last_look = time.time()
        due = work_due()
        new = due - self._seen
        self._seen = due
        if new:
            # Something that stays due without being sendable (the service switched off or signed out, another account, a gate that says
            # later) is the same marker at the next look: it starts nothing again. The maintenance cycle sweeps those every 13-17 minutes.
            g.log(f"LimitWatch: {len(new)} new thing(s) to do for a paused service or a saved change: starting limitCheck", "info")
            xbmc.executebuiltin('RunPlugin("plugin://plugin.video.seren/?action=limitCheck")')
