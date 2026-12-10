import xbmcgui

from resources.lib.database.skinManager import SkinManager
from resources.lib.gui.windows.manual_caching import ManualCacheWindow
from resources.lib.gui.windows.source_window import SourceWindow
from resources.lib.modules.download_manager import create_task as download_file
from resources.lib.modules.exceptions import InvalidSourceType
from resources.lib.modules.exceptions import NoFilesSelected
from resources.lib.modules.exceptions import UnsupportedDebridProvider
from resources.lib.modules.globals import g
from resources.lib.modules.helpers import Resolverhelper
from resources.lib.modules.helpers import SourcesHelper
from resources.lib.modules import release_memory
from resources.lib.modules.source_sorter import SourceSorter
from resources.lib.modules.source_sorter import pin_state


class SourceSelect(SourceWindow):
    """
    Window for source select
    """

    def __init__(self, xml_file, location, item_information=None, sources=None, uncached=None):
        super().__init__(xml_file, location, item_information=item_information, sources=sources)
        self.uncached_sources = uncached or []
        # (sources, uncached) from the last Full Scrape done in this window, else None; the caller reads it after
        # doModal so a later re-open of the window lists the newer results
        self.refreshed = None
        self.position = -1
        self.stream_link = False
        self.setProperty("instant_close", "false")
        self.setProperty("resolving", "false")

    def doModal(self):
        """
        Opens window in an interactive mode and runs background scripts
        :return:
        """
        super().doModal()
        return self.stream_link

    def handle_action(self, action_id, control_id=None):
        self.position = self.display_list.getSelectedPosition()

        if action_id == 117:
            menu_items = [("play", g.get_language_string(30320))]
            if g.get_bool_setting("download.enabled"):
                menu_items.append(("download", g.get_language_string(30473)))
            menu_items.append(("file_selection", g.get_language_string(30483)))
            try:
                state = pin_state(self.item_information, self.sources[self.position])
            except Exception:
                state = None
            if state == "none":
                menu_items.append(("pin", g.get_language_string(31819)))
            elif state == "this":
                menu_items.append(("unpin", g.get_language_string(31820)))
            elif state == "other":
                menu_items.append(("pin", g.get_language_string(31821)))
                menu_items.append(("unpin", g.get_language_string(31822)))
            if self._filter_applied:
                menu_items.append(("toggle_filter", g.get_language_string(30694)))
            else:
                menu_items.append(("toggle_filter", g.get_language_string(30693)))

            response = xbmcgui.Dialog().contextmenu([label for _, label in menu_items])
            if response == -1:
                return
            action = menu_items[response][0]

            if action == "play":
                self._resolve_item(False)
            elif action == "download":
                if not (download_location := g.get_setting("download.location")) or download_location == "userdata":
                    g.open_addon_settings(0, 25)
                    g.notification(g.ADDON_NAME, g.get_language_string(30446))
                else:
                    try:
                        download_file(self.sources[self.display_list.getSelectedPosition()], self.item_information)
                        g.notification(g.ADDON_NAME, g.get_language_string(30634), sound=False)
                    except InvalidSourceType as ist:
                        xbmcgui.Dialog().ok(
                            g.ADDON_NAME,
                            g.get_language_string(30641).format(ist.source_type),
                        )
                    except UnsupportedDebridProvider as udp:
                        xbmcgui.Dialog().ok(
                            g.ADDON_NAME,
                            g.get_language_string(31197).format(udp.provider),
                        )
                    except NoFilesSelected:
                        g.notification(g.ADDON_NAME, g.get_language_string(31198), sound=False)

            elif action == "file_selection":
                self._resolve_item(True)
            elif action == "pin":
                self._pin_source()
            elif action == "unpin":
                self._unpin_source()
            elif action == "toggle_filter":
                self.toggle_filter()

        if action_id == 7:
            if control_id == 1000:
                self._resolve_item(False)
            elif control_id == 2001:
                self._open_manual_cache_assist()
            elif control_id == 2003:
                self._full_scrape()
            elif control_id == 2004:
                self._full_scrape(max_timeout=True)
            elif control_id == 2002:
                self.toggle_filter()
            elif control_id == 2999:
                self.close()

    def _resolve_item(self, pack_select):
        if g.get_bool_setting('general.autotrynext') and not pack_select:
            sources = self.sources[self.position :]
        else:
            sources = [self.sources[self.position]]

        resolver_helper = Resolverhelper()
        self.setProperty("resolving", "true")
        self.stream_link = resolver_helper.resolve_silent_or_visible(
            sources,
            self.item_information,
            pack_select,
            overwrite_cache=pack_select,
            manual_pick=True,
        )

        if self.stream_link is None or self.stream_link == "none":
            self.setProperty("resolving", "false")
            resolver_helper.close_window()
            g.notification(g.ADDON_NAME, g.get_language_string(30032), time=2000)
        else:
            self.setProperty("instant_close", "true")
            self.close()

    def _pin_source(self):
        """M11: always use this release for this show. Explicit, so it overrides even a weak (tier 1-2) match."""
        info = self.item_information["info"]
        release_memory.pin(info["trakt_show_id"], self.sources[self.position], info.get("season"))
        g.notification(g.ADDON_NAME, g.get_language_string(31823), time=2000, sound=False)
        self._resort_after_pin_change()

    def _unpin_source(self):
        info = self.item_information["info"]
        release_memory.unpin(info["trakt_show_id"])
        g.notification(g.ADDON_NAME, g.get_language_string(31824), time=2000, sound=False)
        self._resort_after_pin_change()

    def _resort_after_pin_change(self):
        """Re-order the list already on screen with the new pin state, without re-running filters or dedup
        (those already happened; a pin/unpin changes only which release ranks first)."""
        sorter = SourceSorter(self.item_information)
        self.sources = sorter._sort_sources(self.sources)
        if self._filter_applied and self._all_sources is not None:
            self._all_sources = sorter._sort_sources(self._all_sources)
        self.populate_sources_list()
        self.set_default_focus(self.display_list, 2999, control_list_reset=True)

    def _full_scrape(self, max_timeout=False):
        """Ask every enabled scraper of every enabled tier (nothing ends the scrape early, stored releases are
        ignored) and replace the list on screen with the result. The Timeout setting applies, or the maximum timeout
        when max_timeout is set. A cancelled or empty scrape leaves the list as it is."""
        action_args = self.item_information.get("action_args") if self.item_information else None
        if not isinstance(action_args, dict):
            g.log("Full scrape: the item has no action_args, cannot scrape again", "warning")
            g.notification(g.ADDON_NAME, g.get_language_string(31765), time=4000)
            return
        try:
            result = SourcesHelper().get_sources(
                action_args, overwrite_cache=True, full_scrape="max" if max_timeout else True
            )
        except Exception:
            g.log_stacktrace()
            g.notification(g.ADDON_NAME, g.get_language_string(31765), time=4000)
            return
        if not result:  # e.g. no providers enabled
            g.notification(g.ADDON_NAME, g.get_language_string(31765), time=4000)
            return
        uncached, sources_list, item_information = result

        sorted_sources = SourceSorter(item_information or self.item_information).sort_sources(sources_list)
        if not sorted_sources:
            g.notification(g.ADDON_NAME, g.get_language_string(31765), time=4000)
            return

        self.uncached_sources = uncached or []
        self.refreshed = (list(sorted_sources), self.uncached_sources)
        self.replace_sources(sorted_sources)
        g.notification(
            g.ADDON_NAME, g.get_language_string(31766).format(len(sorted_sources)), time=3000, sound=False
        )

    def _open_manual_cache_assist(self):
        newly_cached_source = None
        try:
            window = ManualCacheWindow(
                *SkinManager().confirm_skin_path('manual_caching.xml'),
                item_information=self.item_information,
                sources=self.uncached_sources,
                close_text=g.get_language_string(30624),
            )
            newly_cached_source = window.doModal()
        finally:
            del window

        if newly_cached_source is None:
            return

        # Resolve and play the newly-cached source directly instead of
        # prepending it to the source list and forcing the user to click again.
        resolver_helper = Resolverhelper()
        self.setProperty("resolving", "true")
        self.stream_link = resolver_helper.resolve_silent_or_visible(
            [newly_cached_source],
            self.item_information,
            pack_select=False,
        )

        if self.stream_link is None or self.stream_link == "none":
            # Resolution failed — fall back to prepending so user can try manually
            self.setProperty("resolving", "false")
            resolver_helper.close_window()
            g.log("Newly cached source failed to resolve — adding to source list", "warning")
            self.sources = [newly_cached_source] + self.sources
            self.onInit()
        else:
            self.setProperty("instant_close", "true")
            self.close()
