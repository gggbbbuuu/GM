"""Tells Cross-Service Sync when Kodi is busy starting a video, so a sync run can wait and then carry on.

One shared list of "holds" for TMDb Helper and Seren: properties on Kodi's Home window, written under their plain names so each
add-on reads the other's. Each value is "<expiry time>|<token>", so a hold always ends by itself, even if its writer died.
Buffering, and the last minutes of a video, are read live. Every error means "not busy": a sync is never blocked by a fault here.

This file is kept the same in both add-ons (TMDb Helper monitor/bridge_hold.py, Seren modules/bridgeHold.py).
"""
import time

import xbmc
import xbmcgui

_PREFIX = 'CrossSync.Hold.'
_NAMES = ('TMDbHelper.Start', 'TMDbHelper.Quiet', 'Seren.Start', 'Seren.PreScrape', 'Seren.Prefetch', 'Seren.Quiet')
_REASONS = {
    'TMDbHelper.Start': 'a video is starting',
    'TMDbHelper.Quiet': 'a video just stopped',
    'Seren.Start': 'Seren is scraping or starting a video',
    'Seren.PreScrape': 'Seren is pre-scraping the next episode',
    'Seren.Prefetch': 'Seren is searching in the background',
    'Seren.Quiet': 'a video just stopped',
}

START = 180            # longest a "video is starting" hold lasts
PRESCRAPE = 300
PREFETCH = 300
QUIET = 60             # after a video stops
STARTUP_SETTLE = 60    # after Kodi starts
END_WINDOW = 300       # no new run in the last 5 minutes of a video
REAL_ITEM = 600        # shorter than this is a trailer or background video, not something to wait around
MAX_DELAY = 900        # a due run waits at most this long, then runs anyway
PAUSE_STEP = 90        # a run already going: longest single pause between two of its steps
PAUSE_TOTAL = 120      # and longest total pause in one run
_FAR = 900             # an expiry further ahead than this is not one of ours (the clock moved)

_mine = {}             # {name: token} of the holds this interpreter wrote


def _window():
    return xbmcgui.Window(10000)


def set_hold(name, seconds):
    try:
        now = time.time()
        token = f'{now:.6f}'
        _window().setProperty(_PREFIX + name, f'{now + seconds:.1f}|{token}')
        _mine[name] = token
    except Exception:
        pass


def clear_hold(name, force=False):
    """Clears the hold this interpreter wrote; force=True clears it whoever wrote it."""
    try:
        value = _window().getProperty(_PREFIX + name)
        if value and (force or value.partition('|')[2] == _mine.get(name)):
            _window().clearProperty(_PREFIX + name)
    except Exception:
        pass


def is_real_item(player):
    """False only for a video known to be short (trailer, background video)."""
    try:
        return not 0 < player.getTotalTime() <= REAL_ITEM
    except Exception:
        return True


def hold_reason(start=True):
    """Why Kodi is busy, or '' when it is not. start=True is for starting a new run: it also counts the last minutes of a video."""
    try:
        now = time.time()
        window = _window()
        for name in _NAMES:
            value = window.getProperty(_PREFIX + name)
            if not value:
                continue
            try:
                expiry = float(value.partition('|')[0])
            except ValueError:
                continue
            if now < expiry <= now + _FAR:
                return _REASONS[name]
        if xbmc.getCondVisibility('Player.Caching'):
            return 'a video is buffering'
        if start:
            player = xbmc.Player()
            if player.isPlayingVideo():
                total = player.getTotalTime()
                if total > REAL_ITEM and total - player.getTime() < END_WINDOW:
                    return 'a video is about to end'
    except Exception:
        return ''
    return ''


def wait_clear(max_wait, step=5, start=True, abort=None):
    """Waits while Kodi is busy, at most max_wait seconds. Returns the seconds waited."""
    waited = 0
    monitor = xbmc.Monitor()
    while waited < max_wait and hold_reason(start=start):
        if abort and abort():
            break
        pause = min(step, max_wait - waited)
        if monitor.waitForAbort(pause):
            break
        waited += pause
    return waited
