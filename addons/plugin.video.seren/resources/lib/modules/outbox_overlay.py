"""Shows the watched marks saved while a service is paused (modules/outbox.py) as watched in Seren's local copy of that service.

The lists are built from the local sync tables. A mark that could not be sent leaves them as they were, and a read of the service rewrites them from
what the service holds, which does not have the mark yet. So the saved marks are written into the tables (a) the moment they are saved
(outbox.capture calls write_entry) and (b) again after every read that rewrote the watched rows (apply), but only for the account that is signed
in now. A mark dropped without being sent makes reset_local forget the saved stamp, so the next read puts the tables right. Nothing here makes a
request.

Simkl: Seren keeps per-show counts and one row per movie the service lists; a movie that is not listed yet has no row to update and an episode has
none at all, so a saved Simkl mark only shows where such a row already exists.
"""
from resources.lib.modules import outbox
from resources.lib.modules.globals import g

EPOCH = "2000-01-01T00:00:00.000Z"  # the stamp WeTrakr's local copy has before its first read


def _db(service):
    if service == "mdblist":
        from resources.lib.database.mdblist_sync import MDBListSyncDatabase

        return MDBListSyncDatabase()
    if service == "simkl":
        from resources.lib.database.simkl_sync import SimklSyncDatabase

        return SimklSyncDatabase()
    from resources.lib.database.wetrakr_sync import WeTrakrSyncDatabase

    return WeTrakrSyncDatabase()


def _stamp(entry):
    value = str(entry.get("watched_at") or "")
    if len(value) < 19:
        value = outbox._utc()
    return value[:19] + ".000Z"


def _place(entry):
    """(media, tmdb id, season, episode) of a saved mark, or None when it cannot be placed (no TMDb numbers: an anime shape of Simkl)."""
    media = entry.get("media")
    tmdb = outbox._int(entry.get("tmdb"))
    if media not in ("movie", "ep") or not tmdb:  # an episode is saved as "ep"
        return None
    if media == "movie":
        return "movie", tmdb, None, None
    season, episode = outbox._int(entry.get("season")), outbox._int(entry.get("episode"))
    if season is None or episode is None:
        return None
    return "episode", tmdb, season, episode


def _rating_place(entry):
    """(media type, show or movie tmdb id, season, number) of a saved rating as WeTrakr's local table keeps it, or None."""
    tmdb = outbox._int(entry.get("tmdb"))
    target = entry.get("target")
    if not tmdb or target not in ("movie", "show", "season", "ep"):
        return None
    if target in ("movie", "show"):
        return target, tmdb, None, None
    season = entry.get("season")
    if isinstance(season, bool) or not isinstance(season, int):
        return None
    if target == "season":
        return "season", tmdb, season, None
    episode = outbox._int(entry.get("episode"))
    return ("episode", tmdb, season, episode) if episode else None


def _paint_rating(service, db, entry):
    """Only WeTrakr keeps ratings in a local table (MDBList and Simkl ratings are not stored here): the rating shows in its Rate entry."""
    placed = _rating_place(entry)
    if service != "wetrakr" or placed is None:
        return False
    media, tmdb, season, number = placed
    return bool(db.set_rating_locally(media, tmdb, season, number, entry.get("rating"), _stamp(entry)))


def _unpaint_rating(service, db, entry):
    placed = _rating_place(entry)
    if service != "wetrakr" or placed is None:
        return False
    db.remove_rating_locally(*placed)
    return True


def _paint_list(service, db, entry, listed):
    """MDBList keeps watchlist / collection membership in its own small file, WeTrakr its Plan to Watch table. Simkl's lists are not stored
    here, so there is nothing to show for it."""
    tmdb = outbox._int(entry.get("tmdb"))
    target = entry.get("target")
    if not tmdb or target not in ("movie", "show"):
        return False
    if service == "mdblist" and outbox.is_custom(entry):  # an own list: the rows the Add / Remove Custom List menu entries read
        (db.add_list_membership if listed else db.remove_list_membership)(int(str(entry["list"]).partition(":")[2]), tmdb, target)
        return True
    if service == "mdblist" and entry.get("list") == "dropped":
        db.set_dropped(tmdb, listed)
        return True
    if service == "mdblist" and entry.get("list") not in ("watchlist", "collection"):
        return False  # Drop Show: no local list of its own
    if service == "mdblist":
        from resources.lib.database.mdblist_membership import MDBListMembershipDatabase

        store = MDBListMembershipDatabase()
        (store.add if listed else store.remove)(entry.get("list"), target, tmdb)
        return True
    if service == "wetrakr":
        if entry.get("leaving"):  # a saved removal from On Hold / Dropped
            db.set_status(target, tmdb, entry.get("leaving"), False)
            return True
        db.set_planned(target, tmdb, listed and entry.get("to") not in ("hold", "dropped"))  # hold / dropped: the title left Plan to Watch
        if entry.get("to") in ("hold", "dropped"):
            db.set_status(target, tmdb, entry.get("to"), listed)
        return True
    return False


def local_status(service, entry):
    """The Simkl list this title is on as far as the local copy says: only "completed" for a watched movie (Seren stores no list status)."""
    if service != "simkl" or entry.get("target") != "movie":
        return ""
    return "completed" if _db(service).is_movie_watched(outbox._int(entry.get("tmdb"))) else ""


def paint(service, db, entry):
    """Write one saved mark into the local tables. Never moves a date that is already there."""
    if entry.get("media") == "rate":
        return _unpaint_rating(service, db, entry) if entry.get("op") == "unrate" else _paint_rating(service, db, entry)
    if entry.get("media") == "list":
        return _paint_list(service, db, entry, entry.get("op") != "remove")
    if entry.get("op") == "unwatch":
        return _unwatched(service, db, entry)
    placed = _place(entry)
    if placed is None:
        return False
    media, tmdb, season, episode = placed
    ts = _stamp(entry)
    if service == "mdblist":
        if media == "movie":
            db.execute_sql(
                "INSERT INTO movies (tmdb_id, watched, last_watched_at) VALUES (?, 1, ?) "
                "ON CONFLICT(tmdb_id) DO UPDATE SET watched=1, last_watched_at=COALESCE(last_watched_at, excluded.last_watched_at)",
                (tmdb, ts),
            )
        else:
            db.execute_sql(
                "INSERT INTO episodes (show_tmdb_id, season, number, watched, last_watched_at) VALUES (?, ?, ?, 1, ?) "
                "ON CONFLICT(show_tmdb_id, season, number) DO UPDATE SET watched=1, "
                "last_watched_at=COALESCE(last_watched_at, excluded.last_watched_at)",
                (tmdb, season, episode, ts),
            )
        return True
    if service == "simkl":
        if media != "movie":
            return False
        db.mark_movie_watched_locally(tmdb)
        return True
    if media == "movie":
        db.mark_movie_watched_locally(tmdb, ts)
    else:
        db.mark_episode_watched_locally(tmdb, season, episode, ts)
    return True


def unpaint(service, db, entry):
    """Take one saved mark out of the local tables again (its removal came in while it was still waiting)."""
    if entry.get("op") in ("unwatch", "unrate", "remove"):
        reset_local(service)  # what the service holds is not known here: the next read puts the tables right
        return True
    if entry.get("media") == "rate":
        return _unpaint_rating(service, db, entry)
    if entry.get("media") == "list":
        return _paint_list(service, db, entry, False)
    return _unwatched(service, db, entry)


def _unwatched(service, db, entry):
    """Write the item into the local tables as not watched (a saved watched mark taken out, or a saved unwatched mark shown)."""
    placed = _place(entry)
    if placed is None:
        return False
    media, tmdb, season, episode = placed
    if service == "mdblist":
        if media == "movie":
            db.execute_sql("UPDATE movies SET watched=0, last_watched_at=NULL WHERE tmdb_id=?", (tmdb,))
        else:
            db.execute_sql(
                "UPDATE episodes SET watched=0, last_watched_at=NULL WHERE show_tmdb_id=? AND season=? AND number=?",
                (tmdb, season, episode),
            )
        return True
    if service == "simkl":
        if media != "movie":
            return False
        db.mark_movie_unwatched_locally(tmdb)
        return True
    if media == "movie":
        db.mark_movie_unwatched_locally(tmdb)
    else:
        db.mark_episode_unwatched_locally(tmdb, season, episode)
    return True


def local_watched(service, entry):
    """"watched", "unwatched" or "" (not known) for a movie / episode, from the local tables and without a request. Read before a saved change is
    shown, so a later cancelling action knows what the service held. Nothing is known until the tables have been read once."""
    placed = _place(entry)
    if placed is None or service not in outbox.UNWATCH_SERVICES:
        return ""
    db = _db(service)
    db.refresh_activities()
    media, tmdb, season, episode = placed
    if service == "simkl":
        if media != "movie" or not db.activities or str(db.activities.get("movies_completed_at") or db.base_date) == db.base_date:
            return ""
        return "watched" if db.is_movie_watched(tmdb) else "unwatched"
    if service == "wetrakr":
        if not db.activities or str(db.activities.get("watched_at") or "") in ("", EPOCH):
            return ""
        watched = db.is_movie_watched(tmdb) if media == "movie" else db.is_episode_watched(tmdb, season, episode)
        return "watched" if watched else "unwatched"
    if not db.activities or str(db.activities.get("watched_at") or db.base_date) == db.base_date:
        return ""
    if media == "movie":
        row = db.fetchone("SELECT watched FROM movies WHERE tmdb_id=?", (tmdb,))
    else:
        row = db.fetchone("SELECT watched FROM episodes WHERE show_tmdb_id=? AND season=? AND number=?", (tmdb, season, episode))
    return "watched" if row and row["watched"] else "unwatched"


def shown_as(entry):
    """What the log says after a saved change was written into the local copy: only a watched / unwatched mark is "shown as" one."""
    if entry.get("media") in ("list", "rate"):
        return "written into the local copy"
    return "shown as unwatched" if entry.get("op") == "unwatch" else "shown as watched"


def write_entry(service, entry):
    """Called by outbox.capture right after a mark was saved (the account is the one that is signed in)."""
    if paint(service, _db(service), entry):
        g.log(f"Outbox: {service} {entry.get('key')} {shown_as(entry)}", "info")


def clear_entry(service, entry):
    unpaint(service, _db(service), entry)


def current_account(service):
    """Who is signed in to the service, from what is remembered (no request), or ''."""
    from resources.lib.modules.outbox_send import OutboxSender

    return OutboxSender().account(service, lookup=False)


def apply(service, db):
    """After a read of the service that rewrote the watched rows: write the saved marks of the signed-in account back. Never raises."""
    try:
        marks = outbox.pending_marks(service) + outbox.pending_unwatches(service) + outbox.pending_ratings(service) + outbox.pending_lists(service)
        if not marks:
            return 0
        me = current_account(service)
        done = sum(1 for entry in marks if outbox.same_account(entry.get("account"), me) and paint(service, db, entry))
        if done:
            g.log(f"Outbox: {done} saved {service} change(s) written into the local copy again after the read", "info")
        return done
    except Exception as exc:  # pylint: disable=broad-except
        g.log(f"Outbox: {service} saved marks not shown after the read - {type(exc).__name__}: {exc}", "warning")
        return 0


def reset_local(service):
    """Marks were dropped without being sent: forget the saved stamp so the next read rebuilds the local tables from the service."""
    db = _db(service)
    if service == "mdblist":
        db.execute_sql("UPDATE activities SET watched_at=?, episode_watched_at=? WHERE sync_id=1", (db.base_date, db.base_date))
        db.reset_dropped_stamp()
        db.refresh_activities()
    elif service == "simkl":
        db.execute_sql("UPDATE activities SET movies_completed_at=? WHERE sync_id=1", (db.base_date,))
        db.refresh_activities()
    else:
        db.reset_watched_stamp()
        db.reset_ratings_stamp()   # a rating dropped unsent is in the rating rows too: the next sync reads the ratings in full
        db.reset_planning_stamp()  # the same for a Plan to Watch add (MDBList's lists are read again on every periodic sync)
        db.reset_status_stamp()
