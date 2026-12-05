import datetime
from functools import cached_property

import xbmcgui

from resources.lib.modules.globals import g


def _write_log(service, what, response):
    """The log line of a menu change the service did not take: a change saved for later is not called failed (3.9.271)."""
    from resources.lib.modules import outbox

    if outbox.saved_recently(service):
        return f"Not sent yet, saved for later: {what}"
    return f"Failed to {what}\nResponse: {response}"


class TraktContextMenu:
    """
    Handles manual user interactions to the Trakt API
    """

    def __init__(self, item_information, scope):
        super().__init__()
        trakt_id = item_information["trakt_id"]
        item_type = item_information["action_args"]["mediatype"].lower()
        display_type = self._get_display_name(item_type)

        self._confirm_item_information(item_information)

        _scope_header_strings = {"trakt": 30286, "mdblist": 30961, "simkl": 31085, "wetrakr": 31699}
        self.header_text = g.get_language_string(_scope_header_strings.get(scope, 30961))

        self.dialog_list = []
        options = {}

        if scope == "trakt" and g.get_setting("trakt.auth") and g.get_bool_setting("trakt.enabled", False):
            self._handle_watched_options(item_information, item_type)
            self._handle_unwatched_pickers("trakt", item_information, item_type)
            self._handle_collected_options(item_information, trakt_id, display_type)
            self._handle_watchlist_options(item_information, item_type, trakt_id)
            self._handle_favorited_options(item_information, item_type, trakt_id)
            self._handle_list_options(item_information, trakt_id)

            standard_list = [
                g.get_language_string(31491),
                g.get_language_string(30282).format(display_type),
                g.get_language_string(30283),
            ]

            self.dialog_list.extend(iter(standard_list))
            self._handle_progress_option(item_type, trakt_id)

            options.update(
                {
                    g.get_language_string(30274).format(display_type): {
                        "method": self._add_to_collection,
                        "info_key": "info",
                    },
                    g.get_language_string(30275).format(display_type): {
                        "method": self._remove_from_collection,
                        "info_key": "info",
                    },
                    g.get_language_string(30276): {
                        "method": self._add_to_watchlist,
                        "info_key": "info",
                    },
                    g.get_language_string(30277): {
                        "method": self._remove_from_watchlist,
                        "info_key": "info",
                    },
                    g.get_language_string(30989): {
                        "method": self._add_to_favorites,
                        "info_key": "info",
                    },
                    g.get_language_string(30990): {
                        "method": self._remove_from_favorites,
                        "info_key": "info",
                    },
                    g.get_language_string(30278): {
                        "method": self._mark_watched,
                        "info_key": "info",
                    },
                    g.get_language_string(30279): {
                        "method": self._mark_unwatched,
                        "info_key": "info",
                    },
                    g.get_language_string(31664): {
                        "method": self._trakt_unwatched_seasons,
                        "info_key": "info",
                    },
                    g.get_language_string(31665): {
                        "method": self._trakt_unwatched_episodes,
                        "info_key": "info",
                    },
                    g.get_language_string(30280): {
                        "method": self._add_to_list,
                        "info_key": "info",
                    },
                    g.get_language_string(30281): {
                        "method": self._remove_from_list,
                        "info_key": "info",
                    },
                    g.get_language_string(30282).format(display_type): {
                        "method": self._hide_item,
                        "info_key": "action_args",
                    },
                    g.get_language_string(30283): {
                        "method": self._refresh_meta_information,
                        "info_key": "info",
                    },
                    g.get_language_string(30284): {
                        "method": self._remove_playback_history,
                        "info_key": "info",
                    },
                    g.get_language_string(31491): {
                        "method": self._trakt_manage_lists,
                        "info_key": "info",
                    },
                }
            )

        if scope == "mdblist" and g.get_bool_setting("mdblist.enabled") and (g.get_setting("mdblist.auth") or g.get_setting("mdblist.apikey")):
            # All four item types gate on a local watched signal. Movie/episode use
            # MDBListSyncDatabase's own watched flag directly. tvshow/season have no
            # local episode total of their own, so they compare MDBList's own watched
            # count against episode_count - Trakt's local aggregate, already loaded
            # into item_information identically for all three scopes (see
            # tools.get_item_information()). episode_count is pure catalog metadata
            # (how many episodes exist/have aired), not a Trakt watched-state signal,
            # so borrowing it doesn't depend on Trakt sync being enabled for this user.
            # For a currently-airing season/show it counts episodes aired so far, not
            # full season order (live-confirmed 2026-08-16 against traktSync.db) -
            # this matches Trakt's own gate exactly rather than diverging from it.
            from resources.lib.database.mdblist_sync import MDBListSyncDatabase

            info = item_information["info"]
            partly_watched_show = False
            if item_type in ("movie", "episode"):
                if item_type == "movie":
                    watched = MDBListSyncDatabase().is_movie_watched(info.get("tmdb_id"))
                else:
                    watched = MDBListSyncDatabase().is_episode_watched(
                        info.get("tmdb_show_id"), info.get("season"), info.get("episode")
                    )
            else:
                total = item_information.get("episode_count") or 0
                if item_type == "season":
                    watched_count = MDBListSyncDatabase().get_watched_episode_count(
                        info.get("tmdb_show_id"), info.get("season")
                    )
                else:
                    watched_count = MDBListSyncDatabase().get_watched_episode_count(info.get("tmdb_id"))
                watched = total > 0 and watched_count >= total
                partly_watched_show = item_type == "tvshow" and total > 0 and 0 < watched_count < total
            self.dialog_list.append(g.get_language_string(30955 if watched else 30954))
            if partly_watched_show:
                # a show with only some episodes watched can also be marked unwatched as a whole (GitHub issue #15)
                self.dialog_list.append(g.get_language_string(30955))
            self._handle_unwatched_pickers("mdblist", item_information, item_type)

            # Collection and Watchlist (3.9.134), placed after the watched toggle like Trakt's own order (watched, collected,
            # watchlisted). Gated on the local membership store only: the single applicable option, nothing before the
            # first sync of that kind (no guessing, no live request).
            if item_type in ("movie", "tvshow"):
                from resources.lib.database.mdblist_membership import MDBListMembershipDatabase

                member_type = "movie" if item_type == "movie" else "show"
                membership = MDBListMembershipDatabase()
                collected = membership.is_member("collection", member_type, info.get("tmdb_id"))
                if collected is not None:
                    self.dialog_list.append(g.get_language_string(30275 if collected else 30274).format(display_type))
                watchlisted = membership.is_member("watchlist", member_type, info.get("tmdb_id"))
                if watchlisted is not None:
                    self.dialog_list.append(g.get_language_string(30277 if watchlisted else 30276))

            # Add to Custom List always shows (its picker has its own "New List..."
            # entry, see _mdblist_add_to_list, so it's never a dead end - and hiding it
            # once an item is in every synced list would lock the user out of adding it
            # to a list created after the last sync until the next one lands, since
            # list_items has no delta signal to shrink that window). Remove From Custom
            # List has no such fallback, so it degrades safely: hidden whenever local
            # sync data shows zero membership. Mirrors Trakt's identical
            # _handle_list_options asymmetry in trakt_context_menu.py above.
            list_lookup_id = info.get("tmdb_id") if item_type in ("movie", "tvshow") else info.get("tmdb_show_id")
            list_mediatype = "movie" if item_type == "movie" else "show"
            self.dialog_list.append(g.get_language_string(31044))
            if MDBListSyncDatabase().get_list_membership_count(list_lookup_id, list_mediatype) > 0:
                self.dialog_list.append(g.get_language_string(31045))
            self.dialog_list.append(g.get_language_string(31062))
            # Positioned right after Manage Lists, mirroring Trakt's own standard_list
            # ordering above (Manage Lists, then Drop) - MDBList's dropped shows are
            # shows-only (mdblist.apib's Dropped Shows section: "Shows only"), matching
            # Trakt's own _hide_item, which only offers its "Dropped" picker option for
            # mediatype == "tvshow" too.
            if item_type == "tvshow":
                dropped = MDBListSyncDatabase().is_dropped(info.get("tmdb_id"))
                self.dialog_list.append(g.get_language_string(31813 if dropped else 31544))

            options.update(
                {
                    g.get_language_string(30274).format(display_type): {
                        "method": self._mdblist_add_to_collection,
                        "info_key": "info",
                    },
                    g.get_language_string(30275).format(display_type): {
                        "method": self._mdblist_remove_from_collection,
                        "info_key": "info",
                    },
                    g.get_language_string(30276): {
                        "method": self._mdblist_add_to_watchlist,
                        "info_key": "info",
                    },
                    g.get_language_string(30277): {
                        "method": self._mdblist_remove_from_watchlist,
                        "info_key": "info",
                    },
                    g.get_language_string(30954): {
                        "method": self._mdblist_mark_watched,
                        "info_key": "info",
                    },
                    g.get_language_string(30955): {
                        "method": self._mdblist_mark_unwatched,
                        "info_key": "info",
                    },
                    g.get_language_string(31664): {
                        "method": self._mdblist_unwatched_seasons,
                        "info_key": "info",
                    },
                    g.get_language_string(31665): {
                        "method": self._mdblist_unwatched_episodes,
                        "info_key": "info",
                    },
                    g.get_language_string(31044): {
                        "method": self._mdblist_add_to_list,
                        "info_key": "info",
                    },
                    g.get_language_string(31045): {
                        "method": self._mdblist_remove_from_list,
                        "info_key": "info",
                    },
                    g.get_language_string(31062): {
                        "method": self._mdblist_manage_lists,
                        "info_key": "info",
                    },
                    g.get_language_string(31544): {
                        "method": self._mdblist_drop_show,
                        "info_key": "info",
                    },
                    g.get_language_string(31813): {
                        "method": self._mdblist_undrop_show,
                        "info_key": "info",
                    },
                }
            )
            if item_type not in ("tvshow", "season"):
                # Mirrors Trakt's _handle_progress_option: only show Clear Progress when a
                # local bookmark actually exists, instead of unconditionally offering an
                # action that dead-ends in a "nothing to clear" notification.
                media_type = "movie" if item_type == "movie" else "episode"
                if MDBListSyncDatabase().get_bookmark(
                    info.get("tmdb_id") if item_type == "movie" else info.get("tmdb_show_id"),
                    media_type,
                    info.get("season"),
                    info.get("episode"),
                ):
                    self.dialog_list.append(g.get_language_string(30956))
                    options[g.get_language_string(30956)] = {
                        "method": self._mdblist_clear_progress,
                        "info_key": "info",
                    }

        if scope == "simkl" and g.simkl_signed_in() and g.get_bool_setting("simkl.enabled"):
            # Movie/tvshow have a local watched signal (SimklSyncDatabase) to gate on -
            # show only the applicable toggle. Season/episode have no local schema at
            # all (Simkl's activities sync is show-aggregate only, see
            # _sync_shows()'s docstring), so both options stay shown, same as before.
            if item_type in ("movie", "tvshow"):
                from resources.lib.database.simkl_sync import SimklSyncDatabase

                info = item_information["info"]
                if item_type == "movie":
                    watched = SimklSyncDatabase().is_movie_watched(info.get("tmdb_id"))
                else:
                    watched = SimklSyncDatabase().is_show_fully_watched(info.get("tmdb_id"))
                self.dialog_list.append(g.get_language_string(31087 if watched else 31086))
                if item_type == "tvshow" and SimklSyncDatabase().is_show_partly_watched(info.get("tmdb_id")):
                    # a show with only some episodes watched can also be marked unwatched as a whole (GitHub issue #15)
                    self.dialog_list.append(g.get_language_string(31087))
            else:
                self.dialog_list.extend([g.get_language_string(31086), g.get_language_string(31087)])
            self.dialog_list.append(g.get_language_string(31090))
            options.update(
                {
                    g.get_language_string(31086): {
                        "method": self._simkl_mark_watched,
                        "info_key": "info",
                    },
                    g.get_language_string(31087): {
                        "method": self._simkl_mark_unwatched,
                        "info_key": "info",
                    },
                    g.get_language_string(31090): {
                        "method": self._simkl_set_status,
                        "info_key": "info",
                    },
                }
            )
            # Ratings scoped to movie/tvshow only - Simkl's rating UI (like Trakt's
            # own watchlist/favorites options) has no season/episode precedent, and
            # neither the docs nor either reference addon showed per-episode ratings.
            # Rate is only offered for an item Simkl already has (a watched movie, a show with a synced
            # row): rating an item that is not in the library adds it - an unwatched movie becomes
            # "completed", which the cross-service sync would then carry to Trakt and MDBList as a watched
            # movie. Gated on local data only, like the watched toggle above. Clear Rating stays available.
            if item_type in ("movie", "tvshow"):
                from resources.lib.database.simkl_sync import SimklSyncDatabase

                tmdb_id = item_information["info"].get("tmdb_id")
                if item_type == "movie":
                    can_rate = SimklSyncDatabase().is_movie_watched(tmdb_id)
                else:
                    can_rate = SimklSyncDatabase().is_show_in_library(tmdb_id)
                if can_rate:
                    self.dialog_list.append(g.get_language_string(31088))
                    options[g.get_language_string(31088)] = {
                        "method": self._simkl_rate,
                        "info_key": "info",
                    }
                self.dialog_list.append(g.get_language_string(31089))
                options[g.get_language_string(31089)] = {
                    "method": self._simkl_clear_rating,
                    "info_key": "info",
                }
            # Mirrors MDBList's identical item_type gate on Clear Progress above -
            # playback/resume state is a movie/episode concept, not show/season. Also
            # mirrors Trakt's own _handle_progress_option: only show when a local
            # bookmark actually exists, instead of unconditionally offering an action
            # that dead-ends in a "nothing to clear" notification. Filter logic matches
            # _simkl_remove_playback_history's own row lookup exactly.
            if item_type in ("movie", "episode"):
                from resources.lib.database.simkl_sync import SimklSyncDatabase

                info = item_information["info"]
                media_type = "movie" if item_type == "movie" else "episode"
                bookmark_tmdb_id = info.get("tmdb_id") if item_type == "movie" else info.get("tmdb_show_id")
                season = info.get("season") if media_type == "episode" else None
                number = info.get("episode") if media_type == "episode" else None
                has_bookmark = any(
                    r["tmdb_id"] == bookmark_tmdb_id
                    and (media_type == "movie" or (r["season"] == season and r["number"] == number))
                    for r in SimklSyncDatabase().get_bookmarks(media_type)
                )
                if has_bookmark:
                    self.dialog_list.append(g.get_language_string(31091))
                    options[g.get_language_string(31091)] = {
                        "method": self._simkl_remove_playback_history,
                        "info_key": "info",
                    }

        if scope == "wetrakr" and g.wetrakr_active():
            # Local data only (no request): Set as watched / unwatched gated on WeTrakr's own copy (wetrakr_manager.watched_gate), Rate always
            # (a rating changes nothing else on the account), Reset Resume Position only while the copy holds a resume point. Placed like
            # MDBList's and Simkl's: the watched toggle, then Rate, Clear Progress last. The mirrors live in wetrakr_manager.
            from resources.lib.database.wetrakr_sync import WeTrakrSyncDatabase
            from resources.lib.gui import wetrakr_manager

            wetrakr_target = wetrakr_manager.target_of(item_information["info"])
            if wetrakr_target is not None:
                manager = wetrakr_manager.WeTrakrManager(self.header_text)
                wetrakr_db = WeTrakrSyncDatabase()
                offer_watched, offer_unwatched = wetrakr_manager.watched_gate(
                    wetrakr_db, wetrakr_target, item_information.get("episode_count") or 0
                )
                if offer_watched:
                    self.dialog_list.append(g.get_language_string(wetrakr_manager.STR_SET_WATCHED))
                    options[g.get_language_string(wetrakr_manager.STR_SET_WATCHED)] = {
                        "method": manager.mark_watched,
                        "info_key": "info",
                    }
                if offer_unwatched:
                    self.dialog_list.append(g.get_language_string(wetrakr_manager.STR_SET_UNWATCHED))
                    options[g.get_language_string(wetrakr_manager.STR_SET_UNWATCHED)] = {
                        "method": manager.mark_unwatched,
                        "info_key": "info",
                    }
                if wetrakr_target[0] in ("show", "movie"):  # 3.9.235: Plan to Watch, the entry that applies by the local copy
                    planned = wetrakr_manager.planned_gate(wetrakr_db, wetrakr_target)
                    plan_text = g.get_language_string(wetrakr_manager.STR_PLAN_REMOVE if planned else wetrakr_manager.STR_PLAN_ADD)
                    self.dialog_list.append(plan_text)
                    options[plan_text] = {
                        "method": manager.remove_from_planning if planned else manager.add_to_planning,
                        "info_key": "info",
                    }
                if wetrakr_target[0] == "show":  # 3.9.194: Put on hold, shows only (WeTrakr refuses it on a movie), one way (restore from the On Hold list)
                    held = wetrakr_manager.status_gate(wetrakr_db, wetrakr_target, "hold")
                    hold_text = g.get_language_string(wetrakr_manager.STR_UNHOLD if held else wetrakr_manager.STR_HOLD)
                    self.dialog_list.append(hold_text)
                    options[hold_text] = {"method": manager.remove_from_hold if held else manager.put_on_hold, "info_key": "info"}
                if wetrakr_target[0] in ("show", "movie"):  # Drop: one way, restore from the Dropped Shows / Dropped Movies list (movies 3.9.234)
                    dropped = wetrakr_manager.status_gate(wetrakr_db, wetrakr_target, "dropped")
                    if dropped:
                        drop_text = g.get_language_string(wetrakr_manager.STR_UNDROP)
                    else:
                        drop_text = g.get_language_string(
                            wetrakr_manager.STR_DROP_MOVIE if wetrakr_target[0] == "movie" else wetrakr_manager.STR_DROP
                        )
                    self.dialog_list.append(drop_text)
                    options[drop_text] = {"method": manager.remove_from_dropped if dropped else manager.drop_show, "info_key": "info"}
                rate_text = wetrakr_manager.rate_label(wetrakr_db, wetrakr_target)  # 'Change rating (WeTrakr: X)' from the local copy while rated
                self.dialog_list.append(rate_text)
                options[rate_text] = {"method": manager.rate, "info_key": "info"}
                if wetrakr_manager.has_resume_point(wetrakr_db, wetrakr_target):
                    self.dialog_list.append(g.get_language_string(wetrakr_manager.STR_RESET_RESUME))
                    options[g.get_language_string(wetrakr_manager.STR_RESET_RESUME)] = {
                        "method": manager.reset_resume_point,
                        "info_key": "info",
                    }

        if not self.dialog_list:
            return

        selection = xbmcgui.Dialog().select(
            f"{g.ADDON_NAME}: {self.header_text}",
            self.dialog_list,
        )

        if selection == -1:
            return

        selected_option = self.dialog_list[selection]
        if selected_option not in options:
            return
        else:
            selected_option = options[selected_option]

        selected_option["method"](item_information[selected_option["info_key"]])

    @cached_property
    def trakt_api(self):
        from resources.lib.indexers.trakt import TraktAPI

        return TraktAPI()

    @staticmethod
    def _get_display_name(content_type):
        if content_type == "movie":
            return g.get_language_string(30264)
        else:
            return g.get_language_string(30285)

    def _handle_watchlist_options(self, item_information, item_type, trakt_id):
        if item_type in ["season", "episode"]:
            return
        if item_information["info"]["mediatype"] == "movie":
            from resources.lib.database.trakt_sync.movies import TraktSyncDatabase

            watchlisted = TraktSyncDatabase().is_movie_watchlisted(trakt_id)
        else:
            from resources.lib.database.trakt_sync.shows import TraktSyncDatabase

            watchlisted = TraktSyncDatabase().is_show_watchlisted(self._get_show_id(item_information["info"]))
        self.dialog_list.append(g.get_language_string(30277 if watchlisted else 30276))

    def _handle_favorited_options(self, item_information, item_type, trakt_id):
        if item_type in ["season", "episode"]:
            return
        if item_information["info"]["mediatype"] == "movie":
            from resources.lib.database.trakt_sync.movies import TraktSyncDatabase

            favorited = TraktSyncDatabase().is_movie_favorited(trakt_id)
        else:
            from resources.lib.database.trakt_sync.shows import TraktSyncDatabase

            favorited = TraktSyncDatabase().is_show_favorited(self._get_show_id(item_information["info"]))
        self.dialog_list.append(g.get_language_string(30990 if favorited else 30989))

    def _handle_list_options(self, item_information, trakt_id):
        """Unlike the watchlist/favorited toggles above, Add to Custom List always
        shows regardless of membership - it opens a picker with its own "New List..."
        entry (see _add_to_list), so it's never a dead end, and hiding it once an item
        is in every synced list would lock the user out of adding it to a list created
        on trakt.tv after the last sync until the next sync lands (list_items has no
        delta signal to shrink that window - see _sync_list_items). Remove From Custom
        List has no such fallback, so it degrades safely: hidden whenever local sync
        data shows zero membership (matches the false-positive no-op _remove_from_list
        already guards against). No item_type early-return here (unlike
        _handle_watchlist_options/_handle_favorited_options) - season/episode already
        get both entries today, just resolved to their parent show, matching
        _info_to_trakt_object's force_show=True write behaviour."""
        from resources.lib.database.trakt_sync import TraktSyncDatabase

        if item_information["info"]["mediatype"] == "movie":
            lookup_id, mediatype = trakt_id, "movie"
        else:
            lookup_id, mediatype = self._get_show_id(item_information["info"]), "show"

        self.dialog_list.append(g.get_language_string(30280))
        if TraktSyncDatabase().get_list_membership_count(lookup_id, mediatype) > 0:
            self.dialog_list.append(g.get_language_string(30281))

    def _handle_progress_option(self, item_type, trakt_id):
        from resources.lib.database.trakt_sync.bookmark import TraktSyncDatabase

        if item_type not in ["show", "season"] and TraktSyncDatabase().get_bookmark(trakt_id):
            self.dialog_list.append(g.get_language_string(30284))

    def _handle_collected_options(self, item_information, trakt_id, display_type):
        if item_information["info"]["mediatype"] == "episode":
            return  # Trakt's collection holds movies and shows: on an episode the entry changed the whole show's collection state
        if item_information["info"]["mediatype"] == "movie":
            from resources.lib.database.trakt_sync.movies import TraktSyncDatabase

            collection = [i["trakt_id"] for i in TraktSyncDatabase().get_all_collected_movies()]
        else:
            from resources.lib.database.trakt_sync.shows import TraktSyncDatabase

            collection = TraktSyncDatabase().get_collected_shows(force_all=True)
            collection = {i["trakt_id"] for i in collection if i is not None}
            trakt_id = self._get_show_id(item_information["info"])
        if trakt_id in collection:
            self.dialog_list.append(g.get_language_string(30275).format(display_type))
        else:
            self.dialog_list.append(g.get_language_string(30274).format(display_type))

    def _handle_unwatched_pickers(self, service, item_information, item_type):
        """Unwatched Seasons / Unwatched Episodes, directly after the watched toggle of the Trakt and MDBList menus (shows, seasons and
        episodes). Gated on that service's LOCAL data only: shown when it holds something watched for the show, no request is made."""
        if item_type not in ("tvshow", "season", "episode"):
            return
        from resources.lib.modules import unwatched_picker

        info = item_information["info"]
        try:
            if service == "trakt":
                has_watched = unwatched_picker.trakt_has_watched(self._get_show_id(info))
            else:
                has_watched = unwatched_picker.mdblist_has_watched(
                    info.get("tmdb_id") if item_type == "tvshow" else info.get("tmdb_show_id")
                )
        except Exception:
            g.log_stacktrace()
            return
        if has_watched:
            # An episode has no seasons to pick: only Unwatched Episodes (show and season items keep both; GitHub issue #15)
            if item_type == "episode":
                self.dialog_list.append(g.get_language_string(31665))
            else:
                self.dialog_list.extend([g.get_language_string(31664), g.get_language_string(31665)])

    def _run_unwatched_picker(self, service, info, kind):
        from resources.lib.modules import unwatched_picker

        api = self.trakt_api if service == "trakt" else self.mdblist_api
        unwatched_picker.run(service, info, kind, api, f"{g.ADDON_NAME}: {self.header_text}")

    def _trakt_unwatched_seasons(self, info):
        self._run_unwatched_picker("trakt", info, "seasons")

    def _trakt_unwatched_episodes(self, info):
        self._run_unwatched_picker("trakt", info, "episodes")

    def _mdblist_unwatched_seasons(self, info):
        self._run_unwatched_picker("mdblist", info, "seasons")

    def _mdblist_unwatched_episodes(self, info):
        self._run_unwatched_picker("mdblist", info, "episodes")

    def _handle_watched_options(self, item_information, item_type):
        if item_type in ["movie", "episode"]:
            if item_information["play_count"] > 0:
                self.dialog_list.append(g.get_language_string(30279))
            else:
                self.dialog_list.append(g.get_language_string(30278))
        elif item_information.get("unwatched_episodes", 0) > 0:
            self.dialog_list.append(g.get_language_string(30278))
            # A show with only some episodes watched can also be marked unwatched as a whole (GitHub issue #15)
            if item_type == "tvshow" and (item_information.get("watched_episodes") or 0) > 0:
                self.dialog_list.append(g.get_language_string(30279))
        else:
            self.dialog_list.append(g.get_language_string(30279))

    @staticmethod
    def _confirm_item_information(item_information):
        if item_information is None:
            raise TypeError("Invalid item information passed to Trakt Manager")

    @staticmethod
    def _refresh_meta_information(trakt_object):
        from resources.lib.database import trakt_sync

        trakt_sync.TraktSyncDatabase().clear_specific_item_meta(trakt_object["trakt_id"], trakt_object["mediatype"])
        g.container_refresh()
        g.trigger_widget_refresh()

    @staticmethod
    def _confirm_marked_watched(response, type):
        if response["added"][type] > 0:
            return True
        g.notification(
            f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
            g.get_language_string(30287),
        )
        g.log(f"Failed to mark item as watched\nTrakt Response: {response}")

        return False

    @staticmethod
    def _confirm_marked_unwatched(response, type):
        if response["deleted"][type] > 0:
            return True
        g.notification(
            f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
            g.get_language_string(30287),
        )
        g.log(f"Failed to mark item as unwatched\nTrakt Response: {response}")
        return False

    @staticmethod
    def _confirm_removed_from_list(response, type):
        if response["deleted"][type] > 0:
            return True
        g.notification(
            f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
            g.get_language_string(30287),
        )
        g.log(f"Failed to remove item from list\nTrakt Response: {response}")
        return False

    @staticmethod
    def _list_pages_changed():
        from resources.lib.database.trakt_sync import mark_list_pages_stale

        mark_list_pages_stale()

    @staticmethod
    def _info_to_trakt_object(item_information, force_show=False):
        if force_show and item_information["mediatype"] in ("season", "episode"):
            ids = [{"ids": {"trakt": item_information["trakt_show_id"]}}]
            return {"shows": ids}
        ids = [{"ids": {"trakt": item_information["trakt_id"]}}]
        if item_information["mediatype"] == "movie":
            return {"movies": ids}
        elif item_information["mediatype"] == "season":
            return {"seasons": ids}
        elif item_information["mediatype"] == "tvshow":
            return {"shows": ids}
        elif item_information["mediatype"] == "episode":
            return {"episodes": ids}

    @staticmethod
    def _get_show_id(item_information):
        return (
            item_information["trakt_show_id"]
            if item_information["mediatype"] != "tvshow"
            else item_information["trakt_id"]
        )

    @staticmethod
    def _show_level_info(item_information):
        """3.9.230: the collection entry on a season says "Show" and Trakt takes the whole show (_info_to_trakt_object force_show), but the mirror was
        handed the season, and the MDBList / WeTrakr collection mirrors only act on a whole movie or show: Trakt changed and the other two stayed.
        A season or episode item is passed on as its show."""
        if item_information["mediatype"] not in ("season", "episode"):
            return item_information
        return {
            **item_information,
            "mediatype": "tvshow",
            "tmdb_id": item_information["tmdb_show_id"],
            "trakt_id": item_information["trakt_show_id"],
        }

    def _mark_watched(self, item_information, silent=False):
        response = self.trakt_api.post_json("sync/history", self._info_to_trakt_object(item_information))

        if item_information["mediatype"] == "movie":
            from resources.lib.database.trakt_sync.movies import TraktSyncDatabase

            if not self._confirm_marked_watched(response, "movies"):
                return
            TraktSyncDatabase().mark_movie_watched(item_information["trakt_id"])
        else:
            from resources.lib.database.trakt_sync.shows import TraktSyncDatabase

            if not self._confirm_marked_watched(response, "episodes"):
                return
            if item_information["mediatype"] == "episode":
                TraktSyncDatabase().mark_episode_watched(
                    item_information["trakt_show_id"],
                    item_information["season"],
                    item_information["episode"],
                )
            elif item_information["mediatype"] == "season":
                show_id = item_information["trakt_show_id"]
                season_no = item_information["season"]
                TraktSyncDatabase().mark_season_watched(show_id, season_no, 1)
            elif item_information["mediatype"] == "tvshow":
                TraktSyncDatabase().mark_show_watched(item_information["trakt_id"], 1)

        g.notification(
            f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
            g.get_language_string(30288),
        )
        from resources.lib.modules import cross_sync

        cross_sync.mirror_watched("trakt", item_information, True)
        if not silent:
            g.container_refresh()
            g.trigger_widget_refresh()

    def _mark_unwatched(self, item_information):
        response = self.trakt_api.post_json("sync/history/remove", self._info_to_trakt_object(item_information))

        if item_information["mediatype"] == "movie":
            from resources.lib.database.trakt_sync.movies import TraktSyncDatabase

            if not self._confirm_marked_unwatched(response, "movies"):
                return
            TraktSyncDatabase().mark_movie_unwatched(item_information["trakt_id"])

        else:
            from resources.lib.database.trakt_sync.shows import TraktSyncDatabase

            if not self._confirm_marked_unwatched(response, "episodes"):
                return
            if item_information["mediatype"] == "episode":
                TraktSyncDatabase().mark_episode_unwatched(
                    item_information["trakt_show_id"],
                    item_information["season"],
                    item_information["episode"],
                )
            elif item_information["mediatype"] == "season":
                show_id = item_information["trakt_show_id"]
                season_no = item_information["season"]
                TraktSyncDatabase().mark_season_watched(show_id, season_no, 0)
            elif item_information["mediatype"] == "tvshow":
                TraktSyncDatabase().mark_show_watched(item_information["trakt_id"], 0)

        from resources.lib.database.trakt_sync.bookmark import TraktSyncDatabase

        TraktSyncDatabase().remove_bookmark(item_information["trakt_id"])

        g.notification(
            f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
            g.get_language_string(30289),
        )
        from resources.lib.modules import cross_sync

        cross_sync.mirror_watched("trakt", item_information, False)
        g.container_refresh()
        g.trigger_widget_refresh()

    def _trakt_write_failed(self, response, what):
        """True when Trakt did not take a write (3.9.239). These actions used to show 'done', mark the local copy and mirror to the other
        services whatever Trakt answered; now a failed answer (no response, or HTTP 400 and up) says so and changes nothing."""
        if response is not None and response.ok:
            return False
        g.log(f"Trakt {what} failed: HTTP {getattr(response, 'status_code', None)}", "error")
        g.notification(f"{g.ADDON_NAME}: {g.get_language_string(30286)}", g.get_language_string(30287))
        return True

    def _add_to_collection(self, item_information):
        response = self.trakt_api.post("sync/collection", self._info_to_trakt_object(item_information, True))
        if self._trakt_write_failed(response, "add to collection"):
            return

        if item_information["mediatype"] == "movie":
            from resources.lib.database.trakt_sync.movies import TraktSyncDatabase

            TraktSyncDatabase().mark_movie_collected(item_information["trakt_id"])
        else:
            from resources.lib.database.trakt_sync.shows import TraktSyncDatabase

            trakt_id = self._get_show_id(item_information)
            TraktSyncDatabase().mark_show_collected(trakt_id, 1)

        g.notification(
            f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
            g.get_language_string(30290),
        )
        from resources.lib.modules import cross_sync

        cross_sync.mirror_collection_add_from_trakt(self._show_level_info(item_information))
        g.trigger_widget_refresh()

    def _remove_from_collection(self, item_information):
        response = self.trakt_api.post("sync/collection/remove", self._info_to_trakt_object(item_information, True))
        if self._trakt_write_failed(response, "remove from collection"):
            return

        if item_information["mediatype"] == "movie":
            from resources.lib.database.trakt_sync.movies import TraktSyncDatabase

            TraktSyncDatabase().mark_movie_uncollected(item_information["trakt_id"])
        else:
            from resources.lib.database.trakt_sync.shows import TraktSyncDatabase

            trakt_id = self._get_show_id(item_information)
            TraktSyncDatabase().mark_show_collected(trakt_id, 0)

        g.container_refresh()
        g.notification(
            f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
            g.get_language_string(30291),
        )
        from resources.lib.modules import cross_sync

        cross_sync.mirror_collection_remove_from_trakt(self._show_level_info(item_information))
        g.trigger_widget_refresh()

    def _add_to_watchlist(self, item_information):
        response = self.trakt_api.post("sync/watchlist", self._info_to_trakt_object(item_information, True))
        if self._trakt_write_failed(response, "add to watchlist"):
            return

        if item_information["mediatype"] == "movie":
            from resources.lib.database.trakt_sync.movies import TraktSyncDatabase

            TraktSyncDatabase().mark_movie_watchlisted(item_information["trakt_id"], True)
        else:
            from resources.lib.database.trakt_sync.shows import TraktSyncDatabase

            trakt_id = self._get_show_id(item_information)
            TraktSyncDatabase().mark_show_watchlisted(trakt_id, True)

        g.notification(
            f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
            g.get_language_string(30292),
        )
        from resources.lib.modules import cross_sync

        cross_sync.mirror_watchlist_add_from_trakt(item_information)
        g.trigger_widget_refresh()

    def _remove_from_watchlist(self, item_information):
        response = self.trakt_api.post("sync/watchlist/remove", self._info_to_trakt_object(item_information, True))
        if self._trakt_write_failed(response, "remove from watchlist"):
            return

        if item_information["mediatype"] == "movie":
            from resources.lib.database.trakt_sync.movies import TraktSyncDatabase

            TraktSyncDatabase().mark_movie_watchlisted(item_information["trakt_id"], False)
        else:
            from resources.lib.database.trakt_sync.shows import TraktSyncDatabase

            trakt_id = self._get_show_id(item_information)
            TraktSyncDatabase().mark_show_watchlisted(trakt_id, False)

        g.container_refresh()
        g.notification(
            f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
            g.get_language_string(30293),
        )
        from resources.lib.modules import cross_sync

        cross_sync.mirror_watchlist_remove_from_trakt(item_information)
        g.trigger_widget_refresh()

    def _add_to_favorites(self, item_information):
        response = self.trakt_api.post("sync/favorites", self._info_to_trakt_object(item_information, True))

        if response is not None and response.status_code == 420:
            g.notification(
                f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
                g.get_language_string(30993),
            )
            return

        if self._trakt_write_failed(response, "add to favorites"):
            return

        if item_information["mediatype"] == "movie":
            from resources.lib.database.trakt_sync.movies import TraktSyncDatabase

            TraktSyncDatabase().mark_movie_favorited(item_information["trakt_id"], True)
        else:
            from resources.lib.database.trakt_sync.shows import TraktSyncDatabase

            trakt_id = self._get_show_id(item_information)
            TraktSyncDatabase().mark_show_favorited(trakt_id, True)

        g.notification(
            f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
            g.get_language_string(30991),
        )
        self._list_pages_changed()
        g.trigger_widget_refresh()

    def _remove_from_favorites(self, item_information):
        response = self.trakt_api.post("sync/favorites/remove", self._info_to_trakt_object(item_information, True))
        if self._trakt_write_failed(response, "remove from favorites"):
            return

        if item_information["mediatype"] == "movie":
            from resources.lib.database.trakt_sync.movies import TraktSyncDatabase

            TraktSyncDatabase().mark_movie_favorited(item_information["trakt_id"], False)
        else:
            from resources.lib.database.trakt_sync.shows import TraktSyncDatabase

            trakt_id = self._get_show_id(item_information)
            TraktSyncDatabase().mark_show_favorited(trakt_id, False)

        self._list_pages_changed()
        g.container_refresh()
        g.notification(
            f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
            g.get_language_string(30992),
        )
        g.trigger_widget_refresh()

    def _create_list(self):
        name = g.get_keyboard_input(heading=g.get_language_string(31047))
        if not name:
            return None
        private = xbmcgui.Dialog().yesno(
            f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
            g.get_language_string(31048),
        )
        response = self.trakt_api.post(
            "users/me/lists", {"name": name, "privacy": "private" if private else "public"}
        )
        if response is None or response.status_code != 201:
            g.notification(
                f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
                g.get_language_string(30287),
            )
            g.log(f"Failed to create Trakt list\nResponse: {response}")
            return None
        try:
            list_id = response.json().get("ids", {}).get("trakt")
        except ValueError:
            list_id = None
        if list_id is None:
            g.notification(
                f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
                g.get_language_string(30287),
            )
            g.log(f"Failed to parse Trakt create-list response\nResponse: {response}")
            return None
        return {"trakt_id": list_id, "name": name}

    def _add_to_list(self, item_information):
        from resources.lib.modules.metadataHandler import MetadataHandler

        get = MetadataHandler.get_trakt_info
        lists = self.trakt_api.get_json("users/me/lists") or []
        labels = [g.get_language_string(31046)] + [get(i, "name") for i in lists]
        selection = xbmcgui.Dialog().select(
            f"{g.ADDON_NAME}: {g.get_language_string(30296)}",
            labels,
        )
        if selection == -1:
            return
        if selection == 0:
            target = self._create_list()
            if target is None:
                return
            target_id, target_name = target["trakt_id"], target["name"]
        else:
            target = lists[selection - 1]
            target_id, target_name = target["trakt_id"], get(target, "name")
        response = self.trakt_api.post_json(
            f"users/me/lists/{target_id}/items",
            self._info_to_trakt_object(item_information, True),
        )
        if response is not None:
            # Write-through freshness layer on top of _sync_list_items's periodic full
            # sync (see that method's docstring) - without this, the gate in
            # _handle_list_options would show a stale "not in this list" state until
            # the next sync, on the single most common loop (add, reopen menu).
            from resources.lib.database.trakt_sync import TraktSyncDatabase

            mediatype = "movie" if item_information["mediatype"] == "movie" else "show"
            lookup_id = item_information["trakt_id"] if mediatype == "movie" else self._get_show_id(item_information)
            TraktSyncDatabase().add_list_membership(target_id, lookup_id, mediatype)
            self._list_pages_changed()
        g.notification(
            f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
            g.get_language_string(30294).format(target_name),
        )
        g.trigger_widget_refresh()

    def _remove_from_list(self, item_information):
        from resources.lib.modules.metadataHandler import MetadataHandler

        get = MetadataHandler.get_trakt_info
        lists = self.trakt_api.get_json("users/me/lists") or []
        selection = xbmcgui.Dialog().select(
            f"{g.ADDON_NAME}: {g.get_language_string(30296)}",
            [get(i, "name") for i in lists],
        )
        if selection == -1:
            return
        selection = lists[selection]
        response = self.trakt_api.post_json(
            f'users/me/lists/{selection["trakt_id"]}/items/remove', self._info_to_trakt_object(item_information, True)
        )
        content_type = "movies" if item_information["mediatype"] == "movie" else "shows"
        if not self._confirm_removed_from_list(response, content_type):
            return

        from resources.lib.database.trakt_sync import TraktSyncDatabase

        mediatype = "movie" if item_information["mediatype"] == "movie" else "show"
        lookup_id = item_information["trakt_id"] if mediatype == "movie" else self._get_show_id(item_information)
        TraktSyncDatabase().remove_list_membership(selection["trakt_id"], lookup_id, mediatype)

        self._list_pages_changed()
        g.container_refresh()
        g.notification(
            f"{g.ADDON_NAME}: {g.get_language_string(30286)}",
            g.get_language_string(30295).format(get(selection, "name")),
        )
        g.trigger_widget_refresh()

    def _trakt_manage_lists(self, item_information):
        """Entry point for editing/deleting a Trakt list. Fetches raw (non-normalized)
        list objects via trakt_api.get() rather than get_json(), because get_json() routes
        through _handle_response()'s type-detection/normalization pipeline - ListNormalization
        has no rule for "privacy", and _normalize_info() builds a fresh dict from only the
        mapped fields rather than merging onto the original, so a normalized list object has
        no privacy field at all. The raw response keeps "privacy" and nested "ids". item_information
        is unused; the method signature is fixed by TraktContextMenu's dispatch contract.
        """
        response = self.trakt_api.get("users/me/lists")
        lists = response.json() if response is not None and response.ok else []
        if not lists:
            g.notification(
                f"{g.ADDON_NAME}: {self.header_text}",
                g.get_language_string(31493),
            )
            return

        selection = xbmcgui.Dialog().select(
            f"{g.ADDON_NAME}: {g.get_language_string(30296)}",
            [lst.get("name", "") for lst in lists],
        )
        if selection == -1:
            return
        target = lists[selection]

        actions = [
            g.get_language_string(31492),
            g.get_language_string(31057),
        ]
        action_selection = xbmcgui.Dialog().select(
            f"{g.ADDON_NAME}: {self.header_text}",
            actions,
        )
        if action_selection == -1:
            return

        if action_selection == 0:
            self._trakt_edit_list(target)
        elif action_selection == 1:
            self._trakt_delete_list(target)

    def _trakt_edit_list(self, target):
        """Combined rename+privacy edit, backed by one PUT. See _mdblist_edit_list() for
        the no-op/cancel-safety rationale this mirrors. Trakt's privacy is a 3-value field
        (private/friends/public); the picker below is binary (Private/Public), so a "friends"
        list is only ever touched if the user explicitly picks "Make Private" - picking
        "Make Public" (or cancelling) while current privacy is "friends" is treated as no
        change, since want_private == current_private ("friends" != "private" -> False) is
        False in that case too. This preserves "friends" rather than silently downgrading it
        to public; the cost is that a friends-only list displays as "Public" in this binary
        prompt, a deliberate, known simplification (Seren doesn't otherwise expose "friends").
        """
        current_name = target.get("name", "")
        current_privacy = target.get("privacy", "public")
        current_private = current_privacy == "private"
        list_id = target["ids"]["trakt"]

        name = g.get_keyboard_input(heading=g.get_language_string(31492), default=current_name)
        name_changed = bool(name) and name != current_name

        privacy_selection = xbmcgui.Dialog().select(
            f"{g.ADDON_NAME}: {self.header_text}",
            [g.get_language_string(31055), g.get_language_string(31056)],
            preselect=0 if current_private else 1,
        )
        want_private = privacy_selection == 0
        privacy_changed = privacy_selection != -1 and want_private != current_private

        if not name_changed and not privacy_changed:
            return

        payload = {}
        if name_changed:
            payload["name"] = name
        if privacy_changed:
            payload["privacy"] = "private" if want_private else "public"

        response = self.trakt_api.put(f"users/me/lists/{list_id}", payload)
        if response is None or not response.ok:
            g.notification(
                f"{g.ADDON_NAME}: {self.header_text}",
                g.get_language_string(30287),
            )
            g.log(f"Failed to update Trakt list {list_id}\nResponse: {response}")
            return
        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31494),
        )
        self._list_pages_changed()
        g.container_refresh()
        g.trigger_widget_refresh()

    def _trakt_delete_list(self, target):
        list_id = target["ids"]["trakt"]
        confirmed = xbmcgui.Dialog().yesno(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31060).format(target.get("name", "")),
        )
        if not confirmed:
            return
        response = self.trakt_api.delete_request(f"users/me/lists/{list_id}")
        if response is None or not response.ok:
            g.notification(
                f"{g.ADDON_NAME}: {self.header_text}",
                g.get_language_string(30287),
            )
            g.log(f"Failed to delete Trakt list {list_id}\nResponse: {response}")
            return
        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31496).format(target.get("name", "")),
        )
        self._list_pages_changed()
        g.container_refresh()
        g.trigger_widget_refresh()

    def _hide_item(self, item_information):
        from resources.lib.database.trakt_sync.hidden import TraktSyncDatabase

        if item_information['mediatype'] == "movie":
            section = "calendar"
            sections_display = [g.get_language_string(30298)]
            selection = 0
        else:
            sections_display = [g.get_language_string(30297), g.get_language_string(30298)]
            sections = ["progress_watched", "calendar"]
            if item_information['mediatype'] == "tvshow":
                show_id = item_information.get("trakt_show_id", item_information['trakt_id'])
                if show_id in TraktSyncDatabase().get_hidden_items("dropped"):
                    sections_display.append(g.get_language_string(31814))
                    sections.append("undrop")
                elif self._has_watched_episodes(show_id):
                    # Trakt accepts a drop of an unwatched show but never lists it, so it could not be undone (live-probed 2026-12-02)
                    sections_display.append(g.get_language_string(31483))
                    sections.append("dropped")
            selection = xbmcgui.Dialog().select(
                f"{g.ADDON_NAME}: {g.get_language_string(30299)}",
                sections_display,
            )
            if selection == -1:
                return
            section = sections[selection]

        if section == "undrop":
            self._undrop_trakt_show(item_information)
            return

        self.trakt_api.post_json(
            f"users/hidden/{section}",
            self._info_to_trakt_object(item_information, True),
        )

        if item_information['mediatype'] == "movie":
            TraktSyncDatabase().add_hidden_item(item_information['trakt_id'], "movie", section)
        else:
            TraktSyncDatabase().add_hidden_item(
                item_information.get("trakt_show_id", item_information['trakt_id']), "tvshow", section
            )

        g.container_refresh()
        g.notification(
            g.ADDON_NAME,
            g.get_language_string(30300).format(sections_display[selection]),
        )
        g.trigger_widget_refresh()

    @staticmethod
    def _has_watched_episodes(trakt_show_id):
        from resources.lib.database.trakt_sync.hidden import TraktSyncDatabase

        row = TraktSyncDatabase().fetchone("SELECT watched_episodes FROM shows WHERE trakt_id=?", (trakt_show_id,))
        return bool(row and row["watched_episodes"])

    def _undrop_trakt_show(self, item_information):
        from resources.lib.database.trakt_sync.hidden import TraktSyncDatabase

        response = self.trakt_api.post_json("users/hidden/dropped/remove", self._info_to_trakt_object(item_information, True))
        if not response:
            g.notification(g.ADDON_NAME, g.get_language_string(30287))
            return
        TraktSyncDatabase().remove_item("dropped", item_information.get("trakt_show_id", item_information['trakt_id']))
        g.container_refresh()
        g.notification(g.ADDON_NAME, g.get_language_string(31812))
        g.trigger_widget_refresh()

    def _remove_playback_history(self, item_information):
        media_type = "episode" if item_information["mediatype"] != "movie" else "movie"
        # 3.9.236: every page, and a failed read (None) is told apart from "no resume point on Trakt": nothing saved there used to end
        # here with no message, leaving Seren's own resume point and the list as they were
        pages = self.trakt_api.get_all_pages_json_complete(
            f"sync/playback/{media_type}s", timeout=60, limit=50, ignore_cache=True
        )
        if pages is None:
            g.notification(f"{g.ADDON_NAME}: {g.get_language_string(30286)}", g.get_language_string(30287))
            return
        progress = [entry for page in pages for entry in page or []]
        if media_type == "movie":
            progress_ids = [i["playback_id"] for i in progress if i["trakt_id"] == item_information["trakt_id"]]
        else:
            progress_ids = [
                i["playback_id"] for i in progress if i["episode"]["trakt_id"] == item_information["trakt_id"]
            ]

        for i in progress_ids:
            self.trakt_api.delete_request(f"sync/playback/{i}")

        from resources.lib.database.trakt_sync.bookmark import TraktSyncDatabase

        TraktSyncDatabase().remove_bookmark(item_information["trakt_id"])

        g.container_refresh()
        g.notification(g.ADDON_NAME, g.get_language_string(30301))
        g.trigger_widget_refresh()

    @cached_property
    def mdblist_api(self):
        from resources.lib.indexers.mdblist import MDBListAPI

        return MDBListAPI()

    @staticmethod
    def _info_to_mdblist_object(item_information):
        mediatype = item_information["mediatype"]
        if mediatype == "movie":
            return {"movies": [{"ids": {"tmdb": item_information["tmdb_id"]}}]}
        if mediatype == "tvshow":
            return {"shows": [{"ids": {"tmdb": item_information["tmdb_id"]}}]}
        if mediatype == "season":
            return {
                "shows": [
                    {
                        "ids": {"tmdb": item_information["tmdb_show_id"]},
                        "seasons": [{"number": item_information["season"]}],
                    }
                ]
            }
        if mediatype == "episode":
            return {
                "shows": [
                    {
                        "ids": {"tmdb": item_information["tmdb_show_id"]},
                        "seasons": [
                            {
                                "number": item_information["season"],
                                "episodes": [{"number": item_information["episode"]}],
                            }
                        ],
                    }
                ]
            }
        return None

    @staticmethod
    def _mdblist_response_key(mediatype):
        return {"movie": "movies", "tvshow": "shows", "season": "seasons", "episode": "episodes"}.get(mediatype)

    def _mdblist_add_to_watchlist(self, item_information):
        self._mdblist_change_membership(item_information, "watchlist", True)

    def _mdblist_remove_from_watchlist(self, item_information):
        self._mdblist_change_membership(item_information, "watchlist", False)

    def _mdblist_add_to_collection(self, item_information):
        self._mdblist_change_membership(item_information, "collection", True)

    def _mdblist_remove_from_collection(self, item_information):
        self._mdblist_change_membership(item_information, "collection", False)

    def _mdblist_change_membership(self, item_information, kind, add):
        """Add / remove one movie or show to MDBList's watchlist or collection (3.9.134). watchlist/items/{add|remove} takes the
        flat {movies|shows: [{tmdb}]} shape (cross_sync's helper), sync/collection and /remove the nested {ids: {tmdb}} shape.
        The local membership store is written through on success, so the menu flips at once."""
        mediatype = item_information["mediatype"]
        tmdb_id = item_information.get("tmdb_id")
        if mediatype not in ("movie", "tvshow") or not tmdb_id:
            return
        if kind == "watchlist":
            from resources.lib.modules import cross_sync

            payload = cross_sync._mdblist_flat_payload(item_information)  # pylint: disable=protected-access
            path = "watchlist/items/add" if add else "watchlist/items/remove"
        else:
            payload = {("movies" if mediatype == "movie" else "shows"): [{"ids": {"tmdb": tmdb_id}}]}
            path = "sync/collection" if add else "sync/collection/remove"
        response = self.mdblist_api.post_json(path, payload)
        if not response or response.get("error"):
            from resources.lib.modules import outbox

            if outbox.saved_recently("mdblist"):  # 3.9.250: saved for later (the pop-up said so) and already shown on the list
                g.trigger_widget_refresh()
                return
            g.notification(f"{g.ADDON_NAME}: {self.header_text}", g.get_language_string(30287))
            g.log(f"MDBList {path} failed\nResponse: {response}", "warning")
            return

        from resources.lib.database.mdblist_membership import MDBListMembershipDatabase

        member_type = "movie" if mediatype == "movie" else "show"
        store = MDBListMembershipDatabase()
        if add:
            store.add(kind, member_type, int(tmdb_id))
        else:
            store.remove(kind, member_type, int(tmdb_id))
        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31049 if add else 31050).format("Watchlist" if kind == "watchlist" else "Collection"),
        )
        if not add:
            g.container_refresh()
        g.trigger_widget_refresh()

    @staticmethod
    def _mdblist_resync_after_season_mark(item_information):
        if item_information.get("mediatype") != "season":
            return
        from resources.lib.database.mdblist_sync.activities import MDBListSyncDatabase

        g.show_busy_dialog()  # the read takes several seconds with a large watched history
        try:
            MDBListSyncDatabase().resync_after_season_mark(item_information)
        finally:
            g.close_busy_dialog()

    def _mdblist_mark_watched(self, item_information):
        payload = self._info_to_mdblist_object(item_information)
        if payload is None:
            return
        response = self.mdblist_api.post_json("sync/watched", payload)
        key = self._mdblist_response_key(item_information["mediatype"])
        if not response or response.get("updated", {}).get(key, 0) <= 0:
            from resources.lib.modules import outbox

            if not outbox.saved_recently("mdblist"):  # 3.9.246: saved for later (the pop-up said so): "failed" would contradict it
                g.notification(
                    f"{g.ADDON_NAME}: {self.header_text}",
                    g.get_language_string(30287),
                )
            g.log(_write_log("mdblist", "mark item as watched on MDBList", response))
            if outbox.saved_recently("mdblist"):  # 3.9.247: the saved mark is shown as watched: redraw the list
                g.container_refresh()
                g.trigger_widget_refresh()
            return

        from resources.lib.database.mdblist_sync import MDBListSyncDatabase

        MDBListSyncDatabase().write_watched_locally(item_information["mediatype"], item_information)
        self._mdblist_resync_after_season_mark(item_information)
        self._mdblist_clear_playback_entries(item_information)

        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(30957),
        )
        from resources.lib.modules import cross_sync

        cross_sync.mirror_watched("mdblist", item_information, True)
        # 3.9.230: the list is redrawn after every mark, like the Trakt and WeTrakr managers (it was redrawn only when a resume point was cleared)
        g.container_refresh()
        g.trigger_widget_refresh()

    def _mdblist_mark_unwatched(self, item_information):
        payload = self._info_to_mdblist_object(item_information)
        if payload is None:
            return
        response = self.mdblist_api.post_json("sync/watched/remove", payload)
        key = self._mdblist_response_key(item_information["mediatype"])
        if not response or response.get("removed", {}).get(key, 0) <= 0:
            from resources.lib.modules import outbox

            if not outbox.saved_recently("mdblist"):  # 3.9.256: saved for later (the pop-up said so): "failed" would contradict it
                g.notification(
                    f"{g.ADDON_NAME}: {self.header_text}",
                    g.get_language_string(30287),
                )
            g.log(_write_log("mdblist", "mark item as unwatched on MDBList", response))
            if outbox.saved_recently("mdblist"):  # 3.9.256: the saved unwatched mark is shown on the list: redraw it
                g.container_refresh()
                g.trigger_widget_refresh()
            return

        from resources.lib.database.mdblist_sync import MDBListSyncDatabase

        MDBListSyncDatabase().write_unwatched_locally(item_information["mediatype"], item_information)
        self._mdblist_resync_after_season_mark(item_information)

        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(30958),
        )
        from resources.lib.modules import cross_sync

        cross_sync.mirror_watched("mdblist", item_information, False)
        g.container_refresh()  # 3.9.230: it never redrew the list
        g.trigger_widget_refresh()

    def _mdblist_drop_show(self, item_information):
        # dropped_at is required, unlike sync/watched's watched_at (mdblist.apib
        # explicitly documents watched_at as defaulting to current time if omitted -
        # the Dropped Shows section has no such note, and its POST example always
        # includes the field), so it's always sent rather than assumed optional.
        payload = self._info_to_mdblist_object(item_information)
        if payload is None:
            return
        payload["shows"][0]["dropped_at"] = datetime.datetime.now(datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        response = self.mdblist_api.post_json("sync/dropped", payload)
        if not response or response.get("updated", {}).get("shows", 0) <= 0:
            # mdblist.apib: "No new TraktWatched rows are created. If a show is not in
            # watch history, it is returned as not_found" - a show the user has never
            # watched will hit this on every attempt, so it gets its own message rather
            # than the generic failure notification.
            if response and response.get("not_found", {}).get("shows", 0) > 0:
                g.notification(
                    f"{g.ADDON_NAME}: {self.header_text}",
                    g.get_language_string(31546),
                )
            else:
                from resources.lib.modules import outbox

                if not outbox.saved_recently("mdblist"):  # 3.9.257: saved for later (the pop-up said so): "failed" would contradict it
                    g.notification(
                        f"{g.ADDON_NAME}: {self.header_text}",
                        g.get_language_string(30287),
                    )
            g.log(_write_log("mdblist", "drop show on MDBList", response))
            return

        self._write_mdblist_dropped(item_information, True)
        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31545),
        )
        g.container_refresh()  # 3.9.236: Next Up and In Progress leave dropped shows out, the open list is read again
        g.trigger_widget_refresh()

    @staticmethod
    def _write_mdblist_dropped(item_information, dropped):
        from resources.lib.database.mdblist_sync import MDBListSyncDatabase

        MDBListSyncDatabase().set_dropped(item_information.get("tmdb_id"), dropped)

    def _mdblist_undrop_show(self, item_information):
        payload = self._info_to_mdblist_object(item_information)
        if payload is None:
            return
        response = self.mdblist_api.post_json("sync/dropped/remove", payload)
        if not response:
            from resources.lib.modules import outbox

            if not outbox.saved_recently("mdblist"):
                g.notification(f"{g.ADDON_NAME}: {self.header_text}", g.get_language_string(30287))
                g.log(_write_log("mdblist", "restore a dropped show on MDBList", response))
                return
        else:
            self._write_mdblist_dropped(item_information, False)  # not_found = it was not dropped there
            g.notification(f"{g.ADDON_NAME}: {self.header_text}", g.get_language_string(31812))
        g.container_refresh()
        g.trigger_widget_refresh()

    def _mdblist_clear_playback_entries(self, item_information):
        # No notification/refresh here - mark_watched clears silently while Clear Progress reports success/failure.
        mediatype = item_information["mediatype"]
        if mediatype not in ("movie", "episode"):
            return False

        playback = self.mdblist_api.get_json("sync/playback")
        if not playback:
            return False

        if mediatype == "movie":
            entry_ids = [
                i["id"]
                for i in playback
                if i.get("movie") and i["movie"].get("ids", {}).get("tmdb") == item_information["tmdb_id"]
            ]
        else:
            entry_ids = [
                i["id"]
                for i in playback
                if i.get("episode")
                and i.get("show")
                and i["show"].get("ids", {}).get("tmdb") == item_information["tmdb_show_id"]
                and i["episode"].get("season") == item_information["season"]
                and i["episode"].get("number") == item_information["episode"]
            ]

        if not entry_ids:
            return False

        for entry_id in entry_ids:
            self.mdblist_api.post_json("scrobble/clear", {"id": entry_id})

        return True

    def _mdblist_clear_progress(self, item_information):
        if not self._mdblist_clear_playback_entries(item_information):
            g.notification(
                f"{g.ADDON_NAME}: {self.header_text}",
                g.get_language_string(30960),
            )
            return

        g.container_refresh()
        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(30959),
        )
        g.trigger_widget_refresh()

    @staticmethod
    def _info_to_mdblist_list_object(item_information):
        """Flat payload shape required by POST /lists/{listid}/items/{add|remove} - different
        from _info_to_mdblist_object's nested {"ids": {...}} shape used for sync/watched.
        Movie/show granularity only (no season/episode nesting, per the API) - season/episode
        force-resolve to their parent show's tmdb id, mirroring _info_to_trakt_object's
        force_show=True handling of the same limitation on Trakt's own list-items endpoint.
        """
        mediatype = item_information["mediatype"]
        if mediatype == "movie":
            return {"movies": [{"tmdb": item_information["tmdb_id"]}]}
        if mediatype in ("tvshow", "season", "episode"):
            show_tmdb_id = (
                item_information["tmdb_id"] if mediatype == "tvshow" else item_information["tmdb_show_id"]
            )
            return {"shows": [{"tmdb": show_tmdb_id}]}
        return None

    def _mdblist_static_lists(self, allow_saved=False):
        # Static (non-dynamic) only - dynamic/smart lists reject manual add/remove per the
        # API. Deliberately NOT filtered by mediatype: unlike dynamic lists (whose mediatype
        # reflects a real smart-list rule), a static list accepts movies and shows in the
        # same add/remove payload and its own mediatype field is unreliable - live-verified
        # a freshly-created static list keeps mediatype=None even after an item is added to
        # it, which would wrongly and permanently hide it from every future add/remove
        # picker if filtered on that field (my_lists()'s own mediatype filter is a browse-
        # menu display split, not a real write-eligibility constraint - doesn't apply here).
        from resources.lib.modules import outbox
        from resources.lib.modules.outbox_send import OutboxSender

        reply = self.mdblist_api.get_json("lists/user")
        live = [lst for lst in reply if not lst.get("dynamic")] if isinstance(reply, list) else None
        # While MDBList is paused (queue on) the add / remove pickers use the names read before (_mdblist_saved_lists True)
        lists, self._mdblist_saved_lists = outbox.custom_lists_for_picker(live, lambda: OutboxSender().account("mdblist"), allow_saved)
        return lists or []

    def _mdblist_create_list(self):
        name = g.get_keyboard_input(heading=g.get_language_string(31047))
        if not name:
            return None
        private = xbmcgui.Dialog().yesno(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31048),
        )

        response = self.mdblist_api.post("lists/user/add", {"name": name, "private": bool(private)})

        if response is not None and response.status_code == 201:
            try:
                list_id = response.json().get("id")
            except ValueError:
                list_id = None
            if list_id is not None:
                return {"id": list_id, "name": name}

        if response is not None and response.status_code == 403:
            try:
                limit = response.json().get("limit", "")
            except ValueError:
                limit = ""
            g.notification(
                f"{g.ADDON_NAME}: {self.header_text}",
                g.get_language_string(31052).format(limit),
            )
            return None

        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(30287),
        )
        g.log(f"Failed to create MDBList list\nResponse: {response}")
        return None

    def _mdblist_add_to_list(self, item_information):
        payload = self._info_to_mdblist_list_object(item_information)
        if payload is None:
            return
        key = "movies" if "movies" in payload else "shows"

        lists = self._mdblist_static_lists(allow_saved=True)
        new_entry = [] if self._mdblist_saved_lists else [g.get_language_string(31046)]  # a list cannot be created while paused
        labels = new_entry + [lst.get("name", "") for lst in lists]
        selection = xbmcgui.Dialog().select(
            f"{g.ADDON_NAME}: {g.get_language_string(30296)}",
            labels,
        )
        if selection == -1:
            return
        if new_entry and selection == 0:
            target = self._mdblist_create_list()
            if target is None:
                return
        else:
            target = lists[selection - len(new_entry)]

        response = self.mdblist_api.post_json(f"lists/{target['id']}/items/add", payload)
        g.log(f"MDBList add-to-list response: {response}", "debug")
        if response is None:
            from resources.lib.modules import outbox

            if outbox.saved_recently("mdblist"):  # saved for later (the pop-up said so): "failed" would contradict it
                g.trigger_widget_refresh()
                return
            g.notification(
                f"{g.ADDON_NAME}: {self.header_text}",
                g.get_language_string(30287),
            )
            return

        not_found = (response.get("not_found") or {}).get(key, 0)
        if not_found > 0:
            g.notification(
                f"{g.ADDON_NAME}: {self.header_text}",
                g.get_language_string(31051),
            )
            return

        from resources.lib.database.mdblist_sync import MDBListSyncDatabase

        # Write-through freshness layer on top of _sync_list_items's periodic full
        # sync - see TraktContextMenu._add_to_list's identical write-through for why.
        MDBListSyncDatabase().add_list_membership(target["id"], payload[key][0]["tmdb"], key[:-1])

        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31049).format(target["name"]),
        )
        g.trigger_widget_refresh()

    def _mdblist_remove_from_list(self, item_information):
        payload = self._info_to_mdblist_list_object(item_information)
        if payload is None:
            return
        key = "movies" if "movies" in payload else "shows"

        lists = self._mdblist_static_lists(allow_saved=True)
        if not lists:
            g.notification(
                f"{g.ADDON_NAME}: {self.header_text}",
                g.get_language_string(31053),
            )
            return

        selection = xbmcgui.Dialog().select(
            f"{g.ADDON_NAME}: {g.get_language_string(30296)}",
            [lst.get("name", "") for lst in lists],
        )
        if selection == -1:
            return
        target = lists[selection]

        response = self.mdblist_api.post_json(f"lists/{target['id']}/items/remove", payload)
        g.log(f"MDBList remove-from-list response: {response}", "debug")
        if response is None:
            from resources.lib.modules import outbox

            if outbox.saved_recently("mdblist"):  # saved for later (the pop-up said so) and already taken off the local copy
                g.container_refresh()
                g.trigger_widget_refresh()
                return
            g.notification(
                f"{g.ADDON_NAME}: {self.header_text}",
                g.get_language_string(30287),
            )
            return

        not_found = (response.get("not_found") or {}).get(key, 0)
        if not_found > 0:
            g.notification(
                f"{g.ADDON_NAME}: {self.header_text}",
                g.get_language_string(31139),
            )
            return

        from resources.lib.database.mdblist_sync import MDBListSyncDatabase

        MDBListSyncDatabase().remove_list_membership(target["id"], payload[key][0]["tmdb"], key[:-1])

        g.container_refresh()
        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31050).format(target["name"]),
        )
        g.trigger_widget_refresh()

    def _mdblist_manage_lists(self, item_information):
        """Entry point for editing/deleting a static list. Reuses
        _mdblist_static_lists() rather than my_lists()'s own directory, since static lists
        never appear there (see that method's docstring) - this picker is the only place
        they're currently reachable for management. item_information is unused; the method
        signature is fixed by TraktContextMenu's dispatch contract (options[label]["method"]
        is always called with item_information[info_key]).
        """
        lists = self._mdblist_static_lists()
        if not lists:
            g.notification(
                f"{g.ADDON_NAME}: {self.header_text}",
                g.get_language_string(31053),
            )
            return

        selection = xbmcgui.Dialog().select(
            f"{g.ADDON_NAME}: {g.get_language_string(30296)}",
            [lst.get("name", "") for lst in lists],
        )
        if selection == -1:
            return
        target = lists[selection]

        actions = [
            g.get_language_string(31492),
            g.get_language_string(31057),
        ]
        action_selection = xbmcgui.Dialog().select(
            f"{g.ADDON_NAME}: {self.header_text}",
            actions,
        )
        if action_selection == -1:
            return

        if action_selection == 0:
            self._mdblist_edit_list(target)
        elif action_selection == 1:
            self._mdblist_delete_list(target)

    def _mdblist_edit_list(self, target):
        """Combined rename+privacy edit, backed by one PUT. Only fields the user actually
        changed are sent: an untouched or cancelled name prompt omits "name" from the
        payload, and a privacy selection matching the current state (or cancelled with -1)
        omits "private" - this keeps a same-list confirm a true no-op rather than a
        redundant write, and prevents an empty/cancelled step from clobbering the other
        field. See _trakt_edit_list() for the Trakt mirror of this method.
        """
        current_name = target.get("name", "")
        current_private = bool(target.get("private"))

        name = g.get_keyboard_input(heading=g.get_language_string(31492), default=current_name)
        name_changed = bool(name) and name != current_name

        privacy_selection = xbmcgui.Dialog().select(
            f"{g.ADDON_NAME}: {self.header_text}",
            [g.get_language_string(31055), g.get_language_string(31056)],
            preselect=0 if current_private else 1,
        )
        want_private = privacy_selection == 0
        privacy_changed = privacy_selection != -1 and want_private != current_private

        if not name_changed and not privacy_changed:
            return

        payload = {}
        if name_changed:
            payload["name"] = name
        if privacy_changed:
            payload["private"] = want_private

        response = self.mdblist_api.put(f"lists/{target['id']}", payload)
        if response is None or not response.ok:
            g.notification(
                f"{g.ADDON_NAME}: {self.header_text}",
                g.get_language_string(30287),
            )
            g.log(f"Failed to update MDBList list {target['id']}\nResponse: {response}")
            return
        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31495),
        )
        g.container_refresh()
        g.trigger_widget_refresh()

    def _mdblist_delete_list(self, target):
        confirmed = xbmcgui.Dialog().yesno(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31060).format(target.get("name", "")),
        )
        if not confirmed:
            return
        response = self.mdblist_api.delete(f"lists/{target['id']}")
        if response is None or not response.ok:
            g.notification(
                f"{g.ADDON_NAME}: {self.header_text}",
                g.get_language_string(30287),
            )
            g.log(f"Failed to delete MDBList list {target['id']}\nResponse: {response}")
            return
        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31061).format(target.get("name", "")),
        )
        g.container_refresh()
        g.trigger_widget_refresh()

    # region Simkl (scope == "simkl")

    @cached_property
    def simkl_api(self):
        from resources.lib.indexers.simkl import SimklAPI

        return SimklAPI()

    @staticmethod
    def _info_to_simkl_object(item_information, extra_fields=None):
        """Nested shape verified against simkl.apib's POST /sync/history and
        POST /sync/ratings examples - identical structure to
        _info_to_mdblist_object's tmdb-keyed shape above. tmdb-keyed (not simkl_id):
        context-menu items reach here as Trakt objects, which carry tmdb_id, not
        simkl_id. extra_fields (e.g. {"rating": 8}) merges into the per-item dict
        alongside "ids", matching sync/ratings' {"rating": N, "ids": {...}} shape.
        """
        mediatype = item_information["mediatype"]
        extra_fields = extra_fields or {}
        if mediatype == "movie":
            return {"movies": [{**extra_fields, "ids": {"tmdb": item_information["tmdb_id"]}}]}
        if mediatype == "tvshow":
            return {"shows": [{**extra_fields, "ids": {"tmdb": item_information["tmdb_id"]}}]}
        if mediatype == "season":
            return {
                "shows": [
                    {
                        **extra_fields,
                        "ids": {"tmdb": item_information["tmdb_show_id"]},
                        "seasons": [{"number": item_information["season"]}],
                    }
                ]
            }
        if mediatype == "episode":
            return {
                "shows": [
                    {
                        **extra_fields,
                        "ids": {"tmdb": item_information["tmdb_show_id"]},
                        "seasons": [
                            {
                                "number": item_information["season"],
                                "episodes": [{"number": item_information["episode"]}],
                            }
                        ],
                    }
                ]
            }
        return None

    @staticmethod
    def _simkl_response_key(mediatype):
        """sync/history and sync/ratings (and their /remove counterparts) all report
        season/episode-granularity counts under <result_key>.episodes, not
        <result_key>.shows (simkl.apib: "the response always reports the actual
        count of episodes affected in added.episodes, so apps can verify the server
        expanded correctly") - the same field name holds under both added (add
        endpoints) and deleted (remove endpoints), only the top-level key differs."""
        return {"movie": "movies", "tvshow": "shows", "season": "episodes", "episode": "episodes"}.get(mediatype)

    @staticmethod
    def _confirm_simkl_write(response, mediatype, result_key="added"):
        """sync/history and sync/ratings report added.<type>: <int count> on success;
        their /remove counterparts (sync/history/remove, sync/ratings/remove) report
        the same int-count shape but under a top-level deleted key instead of added
        (verified in simkl.apib) - callers for the remove endpoints must pass
        result_key="deleted". NOT the same shape as sync/add-to-list, whose
        added.<type> is an array of echoed items rather than a count (see
        _simkl_set_status, which checks that endpoint's response directly rather
        than reusing this helper)."""
        key = TraktContextMenu._simkl_response_key(mediatype)
        return bool(response) and (response.get(result_key) or {}).get(key, 0) > 0

    def _simkl_numbering_ok(self, item_information, action):
        """3.9.281: a season or an episode marked or unmarked from Simkl's own menu goes to Simkl with TMDb's numbers, and Simkl numbers some
        shows differently, so another season or episode would be marked or removed there. The same check as the copy from another service
        (cross_sync._simkl_season_agrees: the season exists on both sides with about the same episode count; _simkl_episode_agrees: the
        same episode by title and air date). Anything that cannot be checked is refused: nothing is sent, the usual failure note is shown.
        Movies and whole shows need none."""
        mediatype = item_information["mediatype"]
        if mediatype not in ("season", "episode"):
            return True
        from resources.lib.modules import cross_sync

        show_id, season = item_information["tmdb_show_id"], item_information["season"]
        if mediatype == "season":
            agrees = cross_sync._simkl_season_agrees(show_id, season)
            what = f"season {season}"
        else:
            agrees = cross_sync._simkl_episode_agrees(show_id, season, item_information["episode"])
            what = f"season {season} episode {item_information['episode']}"
        if not agrees:
            g.log(f"simkl menu: {what} of tv {show_id} not {action} on Simkl - Simkl numbers it differently, or it could not be checked", "info")
            g.notification(f"{g.ADDON_NAME}: {self.header_text}", g.get_language_string(30287))
        return agrees

    def _simkl_mark_watched(self, item_information):
        payload = self._info_to_simkl_object(item_information)
        if payload is None:
            return
        if not self._simkl_numbering_ok(item_information, "marked watched"):
            return
        if item_information["mediatype"] == "tvshow":
            # 3.9.278: a bare show through sync/history does nothing for a show on Plan to Watch, Hold or Dropped (live-probed 2026-12-01: HTTP 201,
            # 0 episodes, the list unchanged). add-to-list "completed" marks every episode from any list, as TMDb Helper has always sent it.
            payload = {"shows": [{"to": "completed", "ids": {"tmdb": item_information["tmdb_id"]}}]}
            response = self.simkl_api.post_json("sync/add-to-list", payload)
            confirmed = bool(response) and bool((response.get("added") or {}).get("shows"))  # an array of echoed items, not a count
        else:
            response = self.simkl_api.post_json("sync/history", payload)
            confirmed = self._confirm_simkl_write(response, item_information["mediatype"])
        if not confirmed:
            from resources.lib.modules import outbox

            if not outbox.saved_recently("simkl"):  # 3.9.246: saved for later (the pop-up said so): "failed" would contradict it
                g.notification(
                    f"{g.ADDON_NAME}: {self.header_text}",
                    g.get_language_string(30287),
                )
            g.log(_write_log("simkl", "mark item as watched on Simkl", response))
            if outbox.saved_recently("simkl"):  # 3.9.247: the saved mark is shown as watched: redraw the list
                g.container_refresh()
                g.trigger_widget_refresh()
            return

        from resources.lib.database.simkl_sync import SimklSyncDatabase

        mediatype = item_information["mediatype"]
        if mediatype == "movie":
            SimklSyncDatabase().mark_movie_watched_locally(item_information.get("tmdb_id"))
        elif mediatype == "tvshow":
            SimklSyncDatabase().mark_show_watched_locally(item_information.get("tmdb_id"))

        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31092),
        )
        from resources.lib.modules import cross_sync

        # Simkl hides the resume point of a finished item by itself; Seren's own copy of it stayed until the next sync
        cross_sync.clear_resume_simkl(item_information)
        cross_sync.mirror_watched("simkl", item_information, True)
        g.container_refresh()  # 3.9.230: only the widgets were refreshed, the open list stayed as it was
        g.trigger_widget_refresh()

    def _simkl_mark_unwatched(self, item_information):
        payload = self._info_to_simkl_object(item_information)
        if payload is None:
            return
        if not self._simkl_numbering_ok(item_information, "removed"):
            return
        response = self.simkl_api.post_json("sync/history/remove", payload)
        if not self._confirm_simkl_write(response, item_information["mediatype"], "deleted"):
            from resources.lib.modules import outbox

            if not outbox.saved_recently("simkl"):  # 3.9.257: saved for later (the pop-up said so): "failed" would contradict it
                g.notification(
                    f"{g.ADDON_NAME}: {self.header_text}",
                    g.get_language_string(30287),
                )
            g.log(_write_log("simkl", "mark item as unwatched on Simkl", response))
            if outbox.saved_recently("simkl"):  # 3.9.257: the saved unwatched mark is shown on the list: redraw it
                g.container_refresh()
                g.trigger_widget_refresh()
            return

        from resources.lib.database.simkl_sync import SimklSyncDatabase

        mediatype = item_information["mediatype"]
        if mediatype == "movie":
            SimklSyncDatabase().mark_movie_unwatched_locally(item_information.get("tmdb_id"))
        elif mediatype == "tvshow":
            SimklSyncDatabase().mark_show_unwatched_locally(item_information.get("tmdb_id"))

        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31093),
        )
        from resources.lib.modules import cross_sync

        cross_sync.mirror_watched("simkl", item_information, False)
        g.container_refresh()
        g.trigger_widget_refresh()

    def _simkl_rate(self, item_information):
        rating = xbmcgui.Dialog().input(
            g.get_language_string(31104), "", xbmcgui.INPUT_NUMERIC
        )
        if not rating:
            return
        try:
            rating = int(rating)
        except ValueError:
            return
        # Out-of-range values are silently rejected server-side (HTTP 201, item lands
        # in not_found instead of a 4xx) per simkl.apib - validated client-side here
        # so the user gets immediate feedback rather than a same-looking success
        # notification for a write that didn't actually happen.
        if not 1 <= rating <= 10:
            g.notification(
                f"{g.ADDON_NAME}: {self.header_text}",
                g.get_language_string(30287),
            )
            return

        payload = self._info_to_simkl_object(item_information, {"rating": rating})
        if payload is None:
            return
        response = self.simkl_api.post_json("sync/ratings", payload)
        if not self._confirm_simkl_write(response, item_information["mediatype"]):
            from resources.lib.modules import outbox

            if not outbox.saved_recently("simkl"):  # 3.9.249: saved for later (the pop-up said so): "failed" would contradict it
                g.notification(
                    f"{g.ADDON_NAME}: {self.header_text}",
                    g.get_language_string(30287),
                )
            g.log(_write_log("simkl", "rate item on Simkl", response))
            return

        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31094),
        )
        from resources.lib.modules import cross_sync

        cross_sync.mirror_rating_from_simkl(item_information, rating)

    def _simkl_clear_rating(self, item_information):
        payload = self._info_to_simkl_object(item_information)
        if payload is None:
            return
        response = self.simkl_api.post_json("sync/ratings/remove", payload)
        if not self._confirm_simkl_write(response, item_information["mediatype"], "deleted"):
            from resources.lib.modules import outbox

            if not outbox.saved_recently("simkl"):  # 3.9.257: saved for later (the pop-up said so): "failed" would contradict it
                g.notification(
                    f"{g.ADDON_NAME}: {self.header_text}",
                    g.get_language_string(30287),
                )
            g.log(_write_log("simkl", "clear rating on Simkl", response))
            return

        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31095),
        )
        from resources.lib.modules import cross_sync

        cross_sync.mirror_rating_clear_from_simkl(item_information)

    # Movies skip "watching"/"hold": simkl.apib documents movies as atomic - a
    # "watching" write is silently rewritten to "completed" server-side. ("hold" is
    # accepted for movies - live-probed 2026-10-14, 201 - but is not offered here.)
    _SHOW_STATUSES = [
        ("watching", 31099),
        ("plantowatch", 31100),
        ("hold", 31101),
        ("dropped", 31102),
        ("completed", 31103),
    ]
    _MOVIE_STATUSES = [("plantowatch", 31100), ("completed", 31103), ("dropped", 31102)]

    def _simkl_set_status(self, item_information):
        mediatype = item_information["mediatype"]
        statuses = self._MOVIE_STATUSES if mediatype == "movie" else self._SHOW_STATUSES
        selection = xbmcgui.Dialog().select(
            f"{g.ADDON_NAME}: {g.get_language_string(31090)}",
            [g.get_language_string(sid) for _, sid in statuses],
        )
        if selection == -1:
            return
        to_status = statuses[selection][0]

        if mediatype == "movie" and to_status in ("plantowatch", "dropped"):
            # Simkl marks a movie as unwatched the moment it goes to Plan to Watch or Dropped (live-probed
            # 2026-10-14: last_watched_at becomes null), so a watched movie asks first. Shows keep their
            # history through a status change. Local synced data only: no extra Simkl request.
            from resources.lib.database.simkl_sync import SimklSyncDatabase

            if SimklSyncDatabase().is_movie_watched(item_information["tmdb_id"]) and not xbmcgui.Dialog().yesno(
                f"{g.ADDON_NAME}: {g.get_language_string(31090)}",
                g.get_language_string(31554),
            ):
                return

        # A watch-status bucket is a whole-item property in Simkl, not a per-season/
        # episode one - season/episode force-resolve to their parent show's tmdb id,
        # mirroring _info_to_mdblist_list_object's identical force-resolve above.
        if mediatype == "movie":
            payload = {"movies": [{"to": to_status, "ids": {"tmdb": item_information["tmdb_id"]}}]}
            key = "movies"
        else:
            show_tmdb_id = (
                item_information["tmdb_id"] if mediatype == "tvshow" else item_information["tmdb_show_id"]
            )
            payload = {"shows": [{"to": to_status, "ids": {"tmdb": show_tmdb_id}}]}
            key = "shows"

        response = self.simkl_api.post_json("sync/add-to-list", payload)
        if to_status == "dropped" and not (response and (response.get("added") or {}).get(key)):
            # Simkl names Dropped per app: this addon's login takes "dropped", a login from an older Simkl app
            # takes "notinteresting" and answers "dropped" with a 400 (live-probed 2026-10-14).
            payload[key][0]["to"] = "notinteresting"
            response = self.simkl_api.post_json("sync/add-to-list", payload)
        # sync/add-to-list's added.<type> is an array of echoed items, not a count
        # (verified in simkl.apib - different from sync/history/sync/ratings' shape,
        # see _confirm_simkl_write), so length is the success check here.
        if not response or not (response.get("added") or {}).get(key):
            from resources.lib.modules import outbox

            if not outbox.saved_recently("simkl"):  # 3.9.250: saved for later (the pop-up said so): "failed" would contradict it
                g.notification(
                    f"{g.ADDON_NAME}: {self.header_text}",
                    g.get_language_string(30287),
                )
            g.log(_write_log("simkl", "set Simkl status", response))
            return

        if mediatype == "movie" and to_status in ("plantowatch", "dropped"):
            # Write-through: Simkl just marked it unwatched, and the periodic sync only ever adds completed
            # movies, so without this the stale watched flag would keep Rate offered (and the question above).
            from resources.lib.database.simkl_sync import SimklSyncDatabase

            SimklSyncDatabase().mark_movie_unwatched_locally(item_information["tmdb_id"])

        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31096),
        )
        if to_status == "plantowatch":
            from resources.lib.modules import cross_sync

            cross_sync.mirror_watchlist_add_from_simkl(item_information)
        g.container_refresh()
        g.trigger_widget_refresh()

    def _simkl_live_playback_id(self, media_type, tmdb_id, season, number):
        try:
            entries = self.simkl_api.get_json("sync/playback")
        except Exception:
            return None
        if isinstance(entries, dict):
            entries = entries.get("items") or []
        for entry in entries or []:
            if entry.get("type") != media_type:
                continue
            if media_type == "movie":
                ids = (entry.get("movie") or {}).get("ids") or {}
            else:
                episode = entry.get("episode") or {}
                if episode.get("season") != season or episode.get("number") != number:
                    continue
                ids = (entry.get("show") or {}).get("ids") or {}
            if str(ids.get("tmdb")) == str(tmdb_id):
                return entry.get("id")
        return None

    def _simkl_remove_playback_history(self, item_information):
        from resources.lib.database.simkl_sync import SimklSyncDatabase

        mediatype = item_information["mediatype"]
        media_type = "movie" if mediatype == "movie" else "episode"
        tmdb_id = item_information["tmdb_id"] if mediatype == "movie" else item_information["tmdb_show_id"]
        season = item_information.get("season") if media_type == "episode" else None
        number = item_information.get("episode") if media_type == "episode" else None

        simkl_db = SimklSyncDatabase()
        rows = [
            r
            for r in simkl_db.get_bookmarks(media_type)
            if r["tmdb_id"] == tmdb_id
            and (media_type == "movie" or (r["season"] == season and r["number"] == number))
        ]

        if not rows:
            g.notification(
                f"{g.ADDON_NAME}: {self.header_text}",
                g.get_language_string(31098),
            )
            return

        cleared = False
        for row in rows:
            # a row Seren wrote itself at a pause / stop (3.9.132) has no playback id: look it up in Simkl's live list
            playback_id = row["playback_id"] or self._simkl_live_playback_id(media_type, tmdb_id, season, number)
            if not playback_id:
                continue
            try:
                response = self.simkl_api.delete(f"sync/playback/{playback_id}")
            except Exception as e:
                g.log(f"Failed to remove Simkl playback session {playback_id}: {e}", "error")
                continue
            if response is not None and response.ok:
                cleared = True

        if not cleared:
            g.notification(
                f"{g.ADDON_NAME}: {self.header_text}",
                g.get_language_string(30287),
            )
            return

        simkl_db.remove_bookmark(tmdb_id, media_type, season, number)
        g.container_refresh()
        g.notification(
            f"{g.ADDON_NAME}: {self.header_text}",
            g.get_language_string(31097),
        )
        g.trigger_widget_refresh()

    # endregion
