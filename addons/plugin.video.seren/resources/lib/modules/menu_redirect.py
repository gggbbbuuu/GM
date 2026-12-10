"""A page of a watch service that has been switched off is replaced by Seren's main menu (3.9.311, as TMDb Helper 7.5.125).

Kodi's Videos window reopens the last path it showed. The plugin only marks the page (Home property); the service thread replaces it
once the window is idle on exactly that path: a Container.Update from the plugin itself is lost while the window is still loading.
A page Kodi has saved is shown without running the plugin, so the thread also checks each page the window arrives on."""
import sys
import threading
import time
from urllib import parse

import xbmc
import xbmcgui

from resources.lib.modules.globals import g

PLUGIN_ROOT = "plugin://plugin.video.seren/"
REDIRECT_PROPERTY = "seren.menu.redirect"  # '<time>|<path>'
REDIRECT_SECONDS = 10  # a mark older than this is dropped, so it can never take over a later visit
SERVICES = ("trakt", "mdblist", "simkl", "wetrakr")
# Trakt account pages without the prefix (the Trakt rows of Discover, My Movies and My Shows). traktList is left out: it also shows public lists.
TRAKT_PAGES = frozenset((
    "moviesRecommended", "showsRecommended",
    "onDeckMovies", "moviesMyWatchlist", "moviesMyCollection", "moviesMyFavorites", "myWatchedMovies", "myTraktLists", "myLikedLists",
    "onDeckShows", "showsNextUp", "showsMyWatchlist", "showsMyCollection", "showsMyFavorites", "showsRecentlyWatched",
    "showsMyRecentEpisodes", "myUpcomingEpisodes", "showsMyProgress", "myWatchedEpisodes",
    "searchTraktMovieLists", "searchTraktShowLists",
))
SHARED_PAGES = frozenset(("myMovies", "myShows", "syncTools"))  # shown while any service is on: redirected only when all are off


def _enabled(service):
    if service == "mdblist":
        return g.get_setting("mdblist.enabled") == "true"
    return g.get_bool_setting(f"{service}.enabled", service == "wetrakr")  # same defaults as g.trakt_active / g.wetrakr_active


def page_service(action):
    """The service a page belongs to, "all" for a page shared by them, "" for any other page."""
    if not action or action == "traktList":
        return ""
    if action in TRAKT_PAGES:
        return "trakt"
    for service in SERVICES:
        if action.startswith(service) and action[len(service):len(service) + 1].isupper():
            return service
    return "all" if action in SHARED_PAGES else ""


def _switched_off(service):
    return not any(_enabled(s) for s in SERVICES) if service == "all" else not _enabled(service)


def redirect_if_switched_off(action):
    """True when this run was a page of a switched-off service opened in the Videos window: finished with one row, main menu asked for."""
    service = page_service(action)
    if not service or g.PLUGIN_HANDLE < 0:
        return False
    if not _switched_off(service) or not xbmc.getCondVisibility("Window.IsVisible(MyVideoNav.xml)"):
        return False
    path = sys.argv[0] + sys.argv[2]
    g.log(f"{action}: its service is switched off, opening the main menu", "info")
    xbmcgui.Window(10000).setProperty(REDIRECT_PROPERTY, f"{time.time()}|{path}")
    g.cancel_directory()  # one row, succeeded and not saved: never a failed directory (that drops the user out of the add-on)
    return True


class MenuRedirect(threading.Thread):
    def __init__(self):
        super().__init__(name="seren-menu-redirect", daemon=True)
        self._stop_event = threading.Event()
        self._arrived = None  # the Seren page last checked in the Videos window; None while that window is not on screen

    def stop(self):
        self._stop_event.set()

    def run(self):
        monitor, home = xbmc.Monitor(), xbmcgui.Window(10000)
        while not self._stop_event.is_set() and not monitor.abortRequested():
            try:
                self._tick(home)
            except Exception as e:  # pylint: disable=broad-except
                g.log(f"MenuRedirect error: {e}", "warning")
            if monitor.waitForAbort(0.5):
                break

    def _tick(self, home):
        if not xbmc.getCondVisibility("Window.IsVisible(MyVideoNav.xml)"):
            self._arrived = None
        asked = home.getProperty(REDIRECT_PROPERTY)
        when, _, marked = asked.partition("|")
        if asked:
            try:
                stale = time.time() - float(when) > REDIRECT_SECONDS
            except ValueError:
                stale = True
            if stale:
                home.clearProperty(REDIRECT_PROPERTY)
                marked = ""
        if xbmc.getCondVisibility("Container.IsUpdating | Window.IsActive(busydialog) | Window.IsActive(busydialognocancel)"):
            return
        if not xbmc.getCondVisibility("Window.IsMedia"):
            return
        path = xbmc.getInfoLabel("Container.FolderPath")
        if marked and path.rstrip("/") == marked.rstrip("/"):
            home.clearProperty(REDIRECT_PROPERTY)
            self._to_main_menu(path)
        elif path != self._arrived and path.startswith(PLUGIN_ROOT) and xbmc.getCondVisibility("Window.IsVisible(MyVideoNav.xml)"):
            # a saved page of a switched-off service: shown with no plugin run, so there is no mark
            service = page_service(dict(parse.parse_qsl(parse.urlsplit(path).query)).get("action"))
            if service and _switched_off(service):
                self._to_main_menu(path)
            else:
                self._arrived = path

    def _to_main_menu(self, path):
        self._arrived = path
        g.log(f"MenuRedirect: replacing {path} with the main menu", "info")
        xbmc.executebuiltin(f"Container.Update({PLUGIN_ROOT},replace)")
