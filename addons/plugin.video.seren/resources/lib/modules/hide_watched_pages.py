"""Hide Watched for lists that come from MDBList, Simkl and WeTrakr (3.9.238).

Those menus cut their id list into pages first and resolved one page, so watched titles could only be dropped after the cut (a short page, and
no Next Page). With Hide Watched on, page_unwatched() resolves the ids in order, chunk by chunk, drops the watched ones with the local Trakt
data (the same data as the checkmarks) and cuts the pages from what is left. Off, the menus keep their own code path unchanged."""

from resources.lib.modules import service_episode_window
from resources.lib.modules.globals import g


def enabled():
    return g.get_bool_setting("general.hideWatched")


def id_chunks(tmdb_ids, size):
    """The ids of a list that is already in memory, in chunks of one page"""
    return (tmdb_ids[i : i + size] for i in range(0, len(tmdb_ids), size))


def page_unwatched(chunks, media_type, page, limit, resolve):
    """(trakt_list, has_more) for one page of the titles Hide Watched leaves. chunks yields lists of TMDb ids in display order (lazily, so a
    list that is paged by its server is only asked as far as needed); media_type is "movie" or "show"; resolve(ids, media_type) gives Trakt
    objects. Each chunk is put back in the order of its ids before it is cut, so the same page always holds the same titles. One title
    past the page is looked for: has_more is true only when there is one."""
    if media_type == "movie":
        from resources.lib.database.trakt_sync.movies import TraktSyncDatabase as Database
        table = "movies"
    else:
        from resources.lib.database.trakt_sync.shows import TraktSyncDatabase as Database
        table = "shows"
    database = Database()
    want = page * limit + 1
    kept = []
    for ids in chunks:
        if not ids:
            continue
        resolved = service_episode_window.order_like(resolve(ids, media_type), ids)
        kept.extend(database.filter_unwatched(resolved, table))
        if len(kept) >= want:
            break
    g.log(f"Hide Watched pages: {media_type} page {page}, {len(kept)} titles left after dropping the watched ones", "debug")
    return kept[(page - 1) * limit : page * limit], len(kept) > page * limit
