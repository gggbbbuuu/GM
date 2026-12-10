"""4.0.22: the service's periodic jobs run inside the service's own interpreter.

Each RunPlugin is a fresh Kodi Python interpreter that is torn down seconds later. When another add-on starts its
interpreter during that teardown, Kodi's Python can deadlock and every add-on stops working. No RunPlugin from the
service means no Seren interpreter being torn down in the background.
"""
import importlib

import xbmc

from resources.lib.modules.globals import g


def _run(name, job):
    if g.abort_requested():
        return
    try:
        job()
    except Exception as e:
        g.log(f"{name} failed: {e}", "warning")


def _sync(module, cls):
    db = getattr(importlib.import_module(module), cls)()
    try:
        db.sync_activities()
    finally:
        # worker threads of a finished sync must not stay behind in the long-lived service
        for pool in (getattr(db, "task_queue", None), getattr(db, "mill_task_queue", None)):
            if pool is not None:
                pool.close(wait=False)


def sync_trakt():
    _run("syncTraktActivities", lambda: _sync("resources.lib.database.trakt_sync.activities", "TraktSyncDatabase"))


def sync_mdblist():
    _run("syncMDBListActivities", lambda: _sync("resources.lib.database.mdblist_sync.activities", "MDBListSyncDatabase"))


def sync_simkl():
    _run("syncSimklActivities", lambda: _sync("resources.lib.database.simkl_sync.activities", "SimklSyncDatabase"))


def sync_wetrakr():
    _run("syncWeTrakrActivities", lambda: _sync("resources.lib.database.wetrakr_sync.activities", "WeTrakrSyncDatabase"))


def bridge_sync():
    _run("bridgeSync", lambda: importlib.import_module("resources.lib.modules.bridgeSync").run())


def maintenance():
    _run("runMaintenance", lambda: importlib.import_module("resources.lib.common.maintenance").run_maintenance())


def torrent_cache_cleanup():
    _run("torrentCacheCleanup", lambda: importlib.import_module("resources.lib.database.torrentCache").TorrentCache().do_cleanup())


def refresh_widgets_after_sync():
    """After a sync that changed something: refresh directly in the service, through a plugin call anywhere else."""
    if getattr(g, "IN_SERVICE", False):
        _run("widgetRefresh", lambda: g.trigger_widget_refresh(if_playing=False, bridge=False))
    else:
        xbmc.executebuiltin('RunPlugin("plugin://plugin.video.seren/?action=widgetRefresh&playing=False")')
