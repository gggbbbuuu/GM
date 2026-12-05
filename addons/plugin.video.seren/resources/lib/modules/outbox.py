"""Watched marks kept on the device while a watch service is paused, and sent when it answers again.

Phase 2 of the request-limit work (addon/api_limit.py). While MDBList, Simkl or WeTrakr is paused for a daily limit, a change that would
have been sent is saved here instead (setting "Save changes while a service is paused", off by default): a watched mark of ONE movie or ONE
episode, a rating of one item, and an add of ONE movie or show to the watchlist (MDBList watchlist, Simkl / WeTrakr Plan to Watch) or to
the MDBList collection, (7.5.85) an add to or a removal from ONE of the user's own static MDBList lists, and (7.5.80 / 7.5.81) the removals of ONE item: an unwatched mark (MDBList movie / episode, Simkl movie, WeTrakr
movie / episode; (7.5.84) Simkl episode / anime episode), a removed rating, and a removal from the MDBList watchlist / collection, Simkl Plan to Watch or WeTrakr Plan to Watch. Other
removals, whole-show / whole-season watched marks and changes of several items are refused with a notice; everything else (scrobble start /
pause, Trakt) is ignored. A saved change is replaced by a later one of the same item (the latest action wins). On Simkl and WeTrakr an add moves the title off the list it is on, so the title is looked up again just before it is sent and a
change made on the service in the meantime wins. The caller keeps seeing the failure it always saw; this module only adds the saved copy and
one notice.

One file, addon_data/api_limit_outbox.json, guarded by a lock file (several Kodi processes write marks). One entry per service and item,
the first one wins, each carrying the moment of the user's action so the replay is dated then, and the account it was made for.
The same file is used by TMDb Helper and Seren.
"""
import hashlib
import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager

try:
    from tmdbhelper.lib.addon import api_limit
except ImportError:
    from resources.lib.modules import api_limit

SERVICES = ('mdblist', 'simkl', 'wetrakr')
KEEP_SECONDS = 7 * 86400          # saved changes older than this are dropped and reported
MIN_PROGRESS = 80                 # a scrobble/stop at or above this percent is a finished play (Seren raises its own to 80 at least)
MAX_RESUME = 50                   # saved resume points per service (they are the least valuable change: marks must never find the queue full because of them)
RESUME_CUTOFF = 80                # a scrobble/pause at or above this percent is not kept as a resume point (Trakt refuses it too)
LOCK_STALE = 20                   # a lock file older than this is a dead process's
CLAIM_STALE = 300                 # entries claimed by a sender that has not finished after this long are free again
MAX_ENTRIES = 500                 # per service: more is a runaway, not a user
MAX_BULK = 50                     # one write naming several items is saved only up to this many (each is one entry and at least one request later)
MAX_TRIES = 5                     # an entry is given up only after this many failed sends AND GIVE_UP_AFTER since the first one
GIVE_UP_AFTER = 86400             # so that a service or a connection that is down for hours loses nothing
RETRY_WAITS = (0, 300, 900, 3600, 14400, 21600)   # seconds before the next try, by the number of failed tries (the last one repeats)
STOP_AFTER_FAILURES = 2           # this many failed sends in a row end the run: the service or the connection is likely down
WIDE = ('show', 'season')          # a whole show / one whole season (saved with the body that was sent)
UNWATCH_MEDIA = {'mdblist': ('movie', 'ep') + WIDE, 'simkl': ('movie', 'ep', 'anime') + WIDE, 'wetrakr': ('movie', 'ep') + WIDE}   # what an unwatched mark may be saved for (Simkl episodes / anime: looked up per title before the send)
LOOKED_UP = ('simkl',)            # services whose unwatched marks are checked by a lookup of the title just before the send (the local copy has no episode rows to compare)
UNWATCH_SERVICES = tuple(UNWATCH_MEDIA)
SAVED_STATUSES = {'simkl': ('plantowatch', 'hold', 'dropped', 'notinteresting', 'watching'), 'wetrakr': ('hold', 'dropped')}   # status changes of ONE title that are saved
DROP_WORDS = ('dropped', 'notinteresting')   # Simkl names Dropped per login (the add-on tries one, then the other)
DEFAULT_STATUS = {'simkl': 'plantowatch', 'wetrakr': 'planning'}
REMOVAL_LISTS = (('mdblist', 'watchlist'), ('mdblist', 'collection'), ('simkl', 'watchlist'), ('wetrakr', 'watchlist'), ('mdblist', 'dropped'))   # lists where a removal of one title is saved

_local = threading.local()


def _log(message):
    api_limit._log('outbox: ' + message)


# ── Switches ─────────────────────────────────────────────────────────────────────────────────────

def enabled():
    try:
        import xbmcaddon
        return bool(xbmcaddon.Addon(api_limit.ADDON_ID).getSettingBool(api_limit.QUEUE_SETTING))
    except Exception:
        return False


@contextmanager
def bridge_run():
    """A bridge run keeps its own snapshots and retries its own pushes: what it sends is never saved here. Thread-local, because the
    players and the menus share the process of a bridge run."""
    _local.bridge = getattr(_local, 'bridge', 0) + 1
    try:
        yield
    finally:
        _local.bridge -= 1


@contextmanager
def logical(media, tmdb_id, season=None, episode=None):
    """Name the title being played around a write that is tried in several shapes (Simkl: anime entry, TMDb numbers, IMDb / TVDB ids):
    all of them are one play, so the first one saved wins and the others are ignored."""
    try:
        key = _key_of(media, int(tmdb_id), None if season is None else int(season), None if episode is None else int(episode))
    except (TypeError, ValueError):
        key = None
    previous = getattr(_local, 'logical', None)
    _local.logical = key
    try:
        yield
    finally:
        _local.logical = previous


def fingerprint(secret):
    """Who a token or key belongs to, without keeping it."""
    if not secret:
        return ''
    return 'tok:' + hashlib.sha256(str(secret).encode('utf-8')).hexdigest()[:16]


def _simkl_login_marker():
    """Simkl AUTH V2: the access token is renewed every few days, but the refresh token of the sign-in is not rotated, so it is what tells one
    sign-in from another ('' = no V2 login: the token's own fingerprint is used, as before). Without this every renewal would make the
    saved changes look as if they were made for another account. The same function is in TMDb Helper and Seren."""
    try:
        try:
            from tmdbhelper.lib.addon.plugin import get_setting
            refresh = get_setting('simkl_refresh_token', 'str') if get_setting('simkl_auth_version', 'str') == 'v2' else ''
        except ImportError:
            from resources.lib.modules.globals import g
            refresh = g.get_setting('simkl.v2.refresh')
        return fingerprint(refresh) if refresh else ''
    except Exception:
        return ''


def account_from_headers(headers, url='', lookup=True):
    """An account marker from the credentials of a request: the user id inside a WeTrakr token, else a fingerprint of the token or key.
    lookup=False never asks MDBList (only the remembered id counts, else ''): used where a list is being built."""
    try:
        auth = ''
        for name in ('Authorization', 'authorization'):
            if headers and headers.get(name):
                auth = str(headers.get(name))
                break
        token = auth.split(None, 1)[1] if auth.lower().startswith('bearer ') else auth
        if not token:
            from urllib.parse import parse_qs, urlsplit
            token = (parse_qs(urlsplit(url).query).get('apikey') or [''])[0]
        if api_limit.service_for(url) == 'mdblist':
            return _mdblist_id(token, headers, url, lookup) if token else ''      # id only: a renewed token is still the same account
        if api_limit.service_for(url) == 'wetrakr' and token.count('.') == 2:
            import base64
            part = token.split('.')[1]
            user_id = json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4))).get('user_id')
            if user_id:
                return f'id:{user_id}'
        if api_limit.service_for(url) == 'simkl':
            return _simkl_login_marker() or fingerprint(token)    # a V2 login's renewed access token is still the same sign-in
        return fingerprint(token)
    except Exception:
        return ''


def _mdblist_id(token, headers, url, lookup=True):
    """MDBList's user id for this token, 'id:N', or '' when it cannot be read. Seren's MDBList sign-in is renewed from time to time, which
    changes the token but not the account, so the user id is what is compared. GET /user is answered with the daily limit used up (seen
    live) and is not a counted request. Each token is looked up once (remembered in api_limit_accounts.json)."""
    key = fingerprint(token)
    path = os.path.join(api_limit._folder(), 'api_limit_accounts.json')
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            known = json.load(handle)
        known = known if isinstance(known, dict) else {}
    except (OSError, ValueError):
        known = {}
    if known.get(key):
        return known[key]
    if not lookup:
        return ''
    try:
        import requests
        sent = {k: v for k, v in (headers or {}).items() if k.lower() in ('authorization', 'user-agent')}
        reply = requests.get('https://api.mdblist.com/user', headers=sent, params={} if 'Authorization' in sent or 'authorization' in sent else {'apikey': token}, timeout=8)
        user_id = reply.json().get('user_id') if reply.status_code == 200 else None
    except Exception as exc:
        _log(f'MDBList account not read ({type(exc).__name__})')
        return ''
    if not user_id:
        return ''
    known = dict(list(known.items())[-19:])
    known[key] = f'id:{user_id}'
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as handle:
            json.dump(known, handle)
    except OSError:
        pass
    return known[key]


# ── File and lock ────────────────────────────────────────────────────────────────────────────────

def _path():
    return os.path.join(api_limit._folder(), 'api_limit_outbox.json')


@contextmanager
def _locked(timeout=3.0):
    lock = _path() + '.lock'
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    deadline = time.time() + timeout
    held = False
    while not held:
        try:
            handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(handle)
            held = True
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock) > LOCK_STALE:
                    os.remove(lock)
                    continue
            except OSError:
                continue
            if time.time() > deadline:
                break
            time.sleep(0.05)
        except PermissionError:          # Windows: the lock is being deleted by its owner right now
            if time.time() > deadline:
                break
            time.sleep(0.05)
        except OSError:
            break
    try:
        yield held
    finally:
        if held:
            try:
                os.remove(lock)
            except OSError:
                pass


def _load(attempts=1):
    """(data, True) when the file was read or does not exist, (empty, False) when it is there but cannot be read now. A file that is not JSON
    is set aside as .bad and counts as read."""
    path, data, ok = _path(), {}, True
    for attempt in range(attempts):
        try:
            with open(path, 'r', encoding='utf-8') as handle:
                data = json.load(handle)
            ok = True
            break
        except FileNotFoundError:
            ok = True
            break
        except OSError:
            ok = False
            if attempt + 1 < attempts:
                time.sleep(0.1)
        except ValueError:
            ok = True
            if attempts > 1:                # only the writer, under the lock, moves the file
                try:
                    os.replace(path, path + '.bad')
                    _log('the queue file was not readable: set aside as .bad')
                except OSError:
                    ok = False
            break
    data = data if isinstance(data, dict) else {}
    if not isinstance(data.get('entries'), dict):
        data['entries'] = {}
    if not isinstance(data.get('meta'), dict):
        data['meta'] = {}
    return data, ok


def _read():
    """For the readers: an empty queue when the file cannot be read."""
    return _load()[0]


def _write(data):
    path = _path()
    temp = f'{path}.{os.getpid()}.{int(time.time() * 1000)}.tmp'
    try:
        with open(temp, 'w', encoding='utf-8') as handle:
            json.dump(data, handle)
        os.replace(temp, path)
        return True
    except OSError as exc:
        _log(f'queue not saved ({type(exc).__name__})')
        try:
            os.remove(temp)
        except OSError:
            pass
        return False


def _update(change):
    """Run change(data) under the lock and write the file back. Returns its result, None when the lock could not be had."""
    with _locked() as held:
        if not held:
            _log('queue file is locked: nothing changed')
            return None
        data, ok = _load(attempts=5)
        if not ok:
            _log('queue file cannot be read: nothing changed')
            return None                     # writing now would replace everything that is waiting with what little is known
        result = change(data)
        return result if _write(data) else None     # a change that did not reach the disk did not happen


def pending(service=None):
    """Number of saved changes (of one service, or all)."""
    entries = _read()['entries'].values()
    return sum(1 for e in entries if service is None or e.get('service') == service)


def pending_marks(service):
    """The saved watched marks of one service (a movie or an episode), being sent or not: what the lists must still show as watched."""
    marks = [dict(e) for e in _read()['entries'].values()
             if e.get('service') == service and e.get('media') in ('movie', 'ep') and e.get('op') != 'unwatch']
    return sorted(marks, key=lambda e: e.get('queued_at') or 0)


def pending_unwatches(service):
    """The saved unwatched marks of one service (a movie or an episode), being sent or not: what the lists must still show as unwatched.
    An entry without an op is a watched mark."""
    marks = [dict(e) for e in _read()['entries'].values()
             if e.get('service') == service and e.get('media') in ('movie', 'ep', 'anime') and e.get('op') == 'unwatch']
    return sorted(marks, key=lambda e: e.get('queued_at') or 0)


def pending_ratings(service):
    """The saved ratings of one service, being sent or not (the lists must still show them)."""
    ratings = [dict(e) for e in _read()['entries'].values() if e.get('service') == service and e.get('media') == 'rate']
    return sorted(ratings, key=lambda e: e.get('queued_at') or 0)


def pending_lists(service):
    """The saved watchlist / collection adds of one service, being sent or not (the lists must still show them)."""
    adds = [dict(e) for e in _read()['entries'].values() if e.get('service') == service and e.get('media') == 'list']
    return sorted(adds, key=lambda e: e.get('queued_at') or 0)


def same_account(mine, current):
    """True only when both markers are known, of the same kind and equal. Anything else (another account, another kind, unknown) is False:
    the lists never show a mark made under a sign-in that cannot be shown to be the present one."""
    mine, current = mine or '', current or ''
    return bool(mine and current and mine.split(':', 1)[0] == current.split(':', 1)[0] and mine == current)


def _overlay():
    """The add-on's own module that writes a saved mark into its local watched copy (outbox_overlay.py), or None."""
    try:
        try:
            from tmdbhelper.lib.addon import outbox_overlay
        except ImportError:
            from resources.lib.modules import outbox_overlay
        return outbox_overlay
    except Exception as exc:
        _log(f'overlay not available ({type(exc).__name__}: {exc})')
        return None


def _paint(service, entry):
    """Show a mark that was just saved as watched in the local copy now (the lists are built from it). Never raises."""
    if entry.get('media') in WIDE:
        return        # a whole show / season is not shown in the local copy: its episodes are not known here
    try:
        module = _overlay()
        if module is not None:
            module.write_entry(service, entry)
    except Exception as exc:
        _log(f'{service} {entry.get("key")} not shown as watched ({type(exc).__name__}: {exc})')


def _unpaint(service, entry):
    """A saved mark was dropped without being sent (its removal came in): the local copy must not keep showing it. Never raises."""
    if entry.get('media') in WIDE:
        return        # a whole show / season is not shown in the local copy: its episodes are not known here
    try:
        module = _overlay()
        if module is not None:
            module.clear_entry(service, entry)
    except Exception as exc:
        _log(f'{service} {entry.get("key")} not cleared ({type(exc).__name__}: {exc})')


# ── Reading a request ────────────────────────────────────────────────────────────────────────────

def _key_of(media, tmdb_id, season=None, episode=None):
    if media in ('movie', 'show'):
        return f'{media}:{tmdb_id}'
    if media == 'season':
        return f'season:{tmdb_id}:{season}'
    return f'ep:{tmdb_id}:{season}:{episode}'


def _int(value):
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _tmdb(item):
    """TMDb id of {'ids': {'tmdb': n}} or the flat {'tmdb': n}."""
    if not isinstance(item, dict):
        return None
    ids = item.get('ids') if isinstance(item.get('ids'), dict) else item
    return _int(ids.get('tmdb'))


def _one(value):
    """The only member of a list, else None."""
    return value[0] if isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict) else None


def _read_date(entry):
    for name in ('watched_at', 'tracked_at'):
        text = entry.get(name) if isinstance(entry, dict) else None
        if isinstance(text, str) and len(text) >= 19 and text[4] == '-' and text[10] in 'T ':
            return text[:19].replace(' ', 'T')
    return None


def _utc(epoch=None):
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(epoch if epoch is not None else time.time()))


def _parse_watched(service, body):
    """A watched write: ('item', {...}) for exactly one movie or one episode, ('bulk', None) for anything larger, (None, None) when this is
    not a watched mark (a status write such as planning, a list write, an unknown shape)."""
    if not isinstance(body, dict):
        return None, None
    wanted = [k for k in ('movies', 'shows', 'seasons', 'episodes', 'anime') if body.get(k)]
    if not wanted:
        return None, None
    if len(wanted) != 1:
        return 'bulk', None
    group = wanted[0]
    entries = body[group]
    entry = _one(entries)
    if entry is None:
        return 'bulk', None
    if service == 'wetrakr' and entry.get('status', 'watched') != 'watched':
        return None, None
    if group == 'movies':
        tmdb_id = _tmdb(entry)
        return ('item', {'media': 'movie', 'tmdb': tmdb_id, 'date': _read_date(entry)}) if tmdb_id else ('bulk', None)
    if group == 'shows':
        tmdb_id = _tmdb(entry)
        season = _one(entry.get('seasons'))
        if tmdb_id and 'seasons' not in entry and 'episodes' not in entry:
            return 'item', {'media': 'show', 'tmdb': tmdb_id, 'date': None}
        if not (tmdb_id and season):
            return 'bulk', None
        number = _int(season.get('number'))
        if number is None and season.get('number') == 0 and not isinstance(season.get('number'), bool):
            number = 0              # a special
        if number is None:
            return 'bulk', None
        if 'episodes' not in season:
            return 'item', {'media': 'season', 'tmdb': tmdb_id, 'season': number, 'date': None}
        episode = _one(season.get('episodes'))
        ep_number = _int(episode.get('number')) if episode else None
        if not ep_number:
            return 'bulk', None
        return 'item', {'media': 'ep', 'tmdb': tmdb_id, 'season': number, 'episode': ep_number,
                        'date': _read_date(episode) or _read_date(season) or _read_date(entry)}
    if group == 'anime' and service == 'simkl':
        ids = entry.get('ids') if isinstance(entry.get('ids'), dict) else {}
        episode = _one(entry.get('episodes'))
        number = _int(episode.get('number')) if episode else None
        ids = {k: v for k, v in ids.items() if k in ('anilist', 'mal', 'anidb', 'kitsu', 'simkl') and v}
        if not (ids and number):
            return 'bulk', None
        return 'item', {'media': 'anime', 'anime_ids': ids, 'anime_episode': number, 'date': _read_date(episode)}
    return 'bulk', None


def _rating_value(node):
    """A rating of 0 < r <= 10 (kept as it was sent), else None."""
    try:
        value = float(node.get('rating'))
    except (TypeError, ValueError, AttributeError):
        return None
    if not 0 < value <= 10:
        return None
    return int(value) if value == int(value) else value


def _parse_rating(body, remove=False):
    """A rating write: ('item', {...}) for exactly one movie, show, season or episode, ('bulk', None) for anything larger, (None, None) when this
    is not a rating (an unknown shape, a rating outside 0-10). With remove=True the rating field is not needed (the body names the item only)."""
    if not isinstance(body, dict):
        return None, None
    wanted = [k for k in ('movies', 'shows', 'seasons', 'episodes') if body.get(k)]
    if not wanted:
        return None, None
    if len(wanted) != 1:
        return 'bulk', None
    entry = _one(body[wanted[0]])
    if not entry or wanted[0] in ('seasons', 'episodes'):
        return 'bulk', None
    tmdb_id = _tmdb(entry)
    if not tmdb_id:
        return None, None                      # one item known only by another id (imdb ...): nothing that can be sent later
    node, item = entry, {'media': 'rate', 'tmdb': tmdb_id}
    if wanted[0] == 'movies':
        item['target'] = 'movie'
    else:
        seasons = entry.get('seasons')
        if not seasons:
            item['target'] = 'show'
        else:
            season = _one(seasons)
            number = season.get('number') if season else None
            if season is None or isinstance(number, bool) or not isinstance(number, int) or number < 0:
                return 'bulk', None
            item['season'] = number
            if not season.get('episodes'):
                item['target'], node = 'season', season
            else:
                episode = _one(season.get('episodes'))
                ep_number = _int(episode.get('number')) if episode else None
                if not ep_number:
                    return 'bulk', None
                item.update(target='ep', episode=ep_number)
                node = episode
    if not remove:
        rating = _rating_value(node)
        if rating is None:
            return None, None
        item['rating'] = rating
        item['date'] = _read_date({'watched_at': node.get('rated_at')}) if isinstance(node.get('rated_at'), str) else None
    return 'item', item


def _rating_key(item):
    target = item['target']
    if target == 'movie':
        return f'rate:movie:{item["tmdb"]}'
    if target == 'show':
        return f'rate:show:{item["tmdb"]}'
    if target == 'season':
        return f'rate:season:{item["tmdb"]}:{item["season"]}'
    return f'rate:ep:{item["tmdb"]}:{item["season"]}:{item["episode"]}'


def _parse_stop(body, params):
    """A scrobble/stop at or above the finished-play percent: one movie or one episode. None for a pause below it."""
    if not isinstance(body, dict):
        return None
    try:
        progress = float(body.get('progress'))
        threshold = float((params or {}).get('min_progress') or MIN_PROGRESS)
    except (TypeError, ValueError):
        return None
    if progress < threshold:
        return None
    movie = body.get('movie')
    if isinstance(movie, dict):
        tmdb_id = _tmdb(movie)
        return {'media': 'movie', 'tmdb': tmdb_id} if tmdb_id else None
    show = body.get('show')
    if isinstance(show, dict):
        tmdb_id = _tmdb(show)
        season = show.get('season') if isinstance(show.get('season'), dict) else None
        if season:                                    # MDBList (Seren): show > season > episode
            season_number, episode_number = season.get('number'), (season.get('episode') or {}).get('number')
        else:                                         # Simkl / WeTrakr: show + episode
            episode = body.get('episode') if isinstance(body.get('episode'), dict) else {}
            season_number, episode_number = episode.get('season'), episode.get('number')
        try:
            season_number, episode_number = int(season_number), int(episode_number)
        except (TypeError, ValueError):
            return None
        if tmdb_id and season_number >= 0 and episode_number > 0:
            return {'media': 'ep', 'tmdb': tmdb_id, 'season': season_number, 'episode': episode_number}
        return None
    anime = body.get('anime')
    if isinstance(anime, dict) and isinstance(body.get('episode'), dict):
        ids = {k: v for k, v in (anime.get('ids') or {}).items() if k in ('anilist', 'mal', 'anidb', 'kitsu', 'simkl') and v}
        number = _int(body['episode'].get('number'))
        if ids and number:
            return {'media': 'anime', 'anime_ids': ids, 'anime_episode': number}
    return None


def _parse_resume(body, kind, params=None):
    """A scrobble/pause, or a scrobble/stop below the finished-play percent, of ONE movie / episode that has a TMDb id: the item of _parse_stop
    plus 'progress' (0 < p < the cutoff), else None (anime, an item known only by another id, a pause too near the end to be a resume point)."""
    if not isinstance(body, dict):
        return None
    try:
        progress = round(float(body.get('progress')), 2)
        cutoff = float((params or {}).get('min_progress') or MIN_PROGRESS) if kind == 'stop' else float(RESUME_CUTOFF)
    except (TypeError, ValueError):
        return None
    if not 0 < progress < cutoff:
        return None
    item = _parse_stop(dict(body, progress=100), {'min_progress': 1})      # the same shapes as a finished play: only the progress differs
    if not item or item['media'] not in ('movie', 'ep'):
        return None
    item['progress'] = progress
    return item


def _resume_body(body, progress):
    """The pause that is sent later: what the add-on sent (ids and position only), with the position as it was read."""
    kept = {k: body[k] for k in ('movie', 'show', 'episode') if isinstance(body.get(k), dict)}
    kept['progress'] = progress
    return json.loads(json.dumps(kept))


def _resume_twin(entry_id):
    """Id of the saved resume point that belongs to the saved mark `service|movie:1` / `service|ep:1:2:3`."""
    service, _, key = entry_id.partition('|')
    return f'{service}|resume:{key}'


def _resume_id(service, item):
    return f'{service}|resume:{_key_of(item["media"], item["tmdb"], item.get("season"), item.get("episode"))}'


ROUTES = {
    'mdblist': {'/sync/watched': 'watched', '/sync/watched/remove': 'remove', '/scrobble/stop': 'stop', '/scrobble/pause': 'pause', '/sync/ratings': 'rate',
                '/sync/ratings/remove': 'unrate', '/watchlist/items/add': 'wl_add', '/watchlist/items/remove': 'wl_remove',
                '/sync/collection': 'coll_add', '/sync/collection/remove': 'coll_remove', '/sync/dropped': 'drop', '/sync/dropped/remove': 'undrop'},
    'simkl': {'/sync/history': 'watched', '/sync/history/remove': 'remove', '/scrobble/stop': 'stop', '/scrobble/pause': 'pause', '/sync/ratings': 'rate',
              '/sync/ratings/remove': 'unrate', '/sync/add-to-list': 'status'},
    'wetrakr': {'/sync/tracking': 'watched', '/sync/tracking/remove': 'remove', '/sync/tracking/remove/all': 'remove',
                '/scrobble/stop': 'stop', '/scrobble/pause': 'pause', '/sync/ratings': 'rate', '/sync/ratings/remove': 'unrate'},
}


LIST_ITEMS_ROUTE = re.compile(r'^/lists/([0-9]+)/items/(add|remove)$')     # MDBList's own static lists (the id is part of the address)


def _kind(service, route):
    """What a write to this address is, or None. The routes of an own MDBList list carry the list's id, so they are matched by pattern."""
    if service == 'mdblist':
        match = LIST_ITEMS_ROUTE.match(route)
        if match:
            return 'custom_add' if match.group(2) == 'add' else 'custom_remove'
    return ROUTES.get(service, {}).get(route)


def _custom_list(route):
    """The saved name of the own list an address writes to: 'custom:<id>'."""
    return f'custom:{LIST_ITEMS_ROUTE.match(route).group(1)}'


def is_custom(entry):
    """A saved add to / removal from one of the user's own MDBList lists."""
    return entry.get('media') == 'list' and str(entry.get('list') or '').startswith('custom:')


def _custom_id(entry):
    return str(entry.get('list') or '').partition(':')[2]


def _rating_payload(service, entry):
    """The body that sends one saved rating, or (op 'unrate') the removal of it. Only Simkl is told when it was rated (the others are not
    documented to take a date)."""
    if entry.get('op') == 'unrate':
        extra = {}
    else:
        extra = {'rating': entry['rating']}
        if service == 'simkl':
            extra['rated_at'] = entry['watched_at'] + 'Z'
    ids = {'tmdb': entry['tmdb']}
    target = entry['target']
    if target == 'movie':
        return {'movies': [{'ids': ids, **extra}]}
    if target == 'show':
        return {'shows': [{'ids': ids, **extra}]}
    if target == 'season':
        return {'shows': [{'ids': ids, 'seasons': [{'number': entry['season'], **extra}]}]}
    return {'shows': [{'ids': ids, 'seasons': [{'number': entry['season'], 'episodes': [{'number': entry['episode'], **extra}]}]}]}


# ── Watchlist and collection adds ────────────────────────────────────────────────────────────────

LIST_ROUTES = {'wl_add': ('watchlist', True), 'wl_remove': ('watchlist', False),
               'coll_add': ('collection', True), 'coll_remove': ('collection', False), 'drop': ('dropped', True), 'undrop': ('dropped', False)}
LIST_TITLES = {'movie': 'movies', 'show': 'shows'}


def _titles(body):
    """(target, TMDb id, node) of every movie or show a body names as a whole (an entry with seasons names parts of a show, not the show)."""
    found = []
    if isinstance(body, dict):
        for target, group in LIST_TITLES.items():
            for node in body.get(group) or []:
                tmdb_id = _tmdb(node)
                if tmdb_id and not node.get('seasons') and not node.get('episodes'):
                    found.append((target, tmdb_id, node))
    return found


def _parse_list(body):
    """A watchlist / collection write: ('item', {...}) for exactly one movie or show, ('bulk', None) for anything larger or a part of a show,
    (None, None) when nothing is named that could be sent later."""
    if not isinstance(body, dict):
        return None, None
    wanted = [k for k in ('movies', 'shows', 'seasons', 'episodes', 'anime') if body.get(k)]
    if not wanted:
        return None, None
    if len(wanted) != 1 or wanted[0] not in ('movies', 'shows'):
        return 'bulk', None
    node = _one(body[wanted[0]])
    if node is None or node.get('seasons') or node.get('episodes'):
        return 'bulk', None
    tmdb_id = _tmdb(node)
    if not tmdb_id:
        return None, None
    return 'item', {'target': 'movie' if wanted[0] == 'movies' else 'show', 'tmdb': tmdb_id}


def _list_key(list_name, target, tmdb_id):
    return f'list:{list_name}:{target}:{tmdb_id}'


def _drop_list_adds(service, titles, list_name='watchlist'):
    """A later removal or status change of these titles: their saved adds must not be sent afterwards. Returns how many were dropped."""
    ids = [f'{service}|{_list_key(list_name, target, tmdb_id)}' for target, tmdb_id, _ in titles]
    if not ids or not pending(service):
        return 0
    dropped = _update(lambda data: [data['entries'].pop(i) for i in ids if i in data['entries']]) or []
    for entry in dropped:
        _unpaint(service, entry)
        _log(f'{service} {entry.get("key")} dropped (a later change of the same title)')
    return len(dropped)


# Simkl takes a movie's watched mark away when the movie goes to one of these lists (a show keeps its episodes); live-probed 2026-10-14
SIMKL_UNWATCHES = ('plantowatch', 'hold', 'dropped', 'notinteresting')


def _unwatching(body):
    """TMDb ids of the movies a Simkl add-to-list body moves to a list that unwatches them."""
    return [_tmdb(n) for n in (body.get('movies') or []) if isinstance(n, dict) and n.get('to') in SIMKL_UNWATCHES and _tmdb(n)]


def _drop_watched_movies(service, tmdb_ids):
    """A later status change took the watched mark of these movies away: a saved one must not be sent after it. Returns how many were dropped."""
    ids = [f'{service}|movie:{tmdb_id}' for tmdb_id in tmdb_ids]
    if not ids or not pending(service):
        return 0
    dropped = _update(lambda data: [data['entries'].pop(i) for i in ids if i in data['entries']]) or []
    for entry in dropped:
        _unpaint(service, entry)
        _log(f'{service} {entry.get("key")} dropped (a later change of the same title)')
    return len(dropped)


def _watched_nodes(body):
    """The parts of a watched write that really mark something watched: a WeTrakr entry with another status does not, and a show entry that
    numbers its episodes without seasons says nothing about which saved episodes it covers."""
    kept = {}
    for group in ('movies', 'shows', 'anime'):
        kept[group] = [n for n in (body.get(group) or []) if isinstance(n, dict) and n.get('status', 'watched') in ('watched', 'completed')
                       and not (group == 'shows' and n.get('episodes') and not n.get('seasons'))]
    return kept


@contextmanager
def list_change():
    """Around a write that only takes a title off a list but has the shape of a whole-show unwatch (Simkl's history/remove with a bare show,
    sent by 'Remove from hold / dropped' and 'Remove from watchlist'): it must never be saved as an unwatched mark."""
    previous = getattr(_local, 'list_change', False)
    _local.list_change = True
    try:
        yield
    finally:
        _local.list_change = previous


def _covered(entries, service, wide):
    """Ids of the saved changes of ONE show that a newer whole-show / whole-season change makes out of date: the episodes and (for a show)
    the seasons inside it, with their resume points; a Simkl show unwatch also wipes the show's ratings there. Anime-shaped entries carry no
    TMDb numbers and are left."""
    found = []
    show, season = wide.get('tmdb'), wide.get('season') if wide['media'] == 'season' else None
    wipes = service == 'simkl' and wide['media'] == 'show' and wide.get('op') == 'unwatch'
    for entry_id, entry in entries.items():
        if entry.get('service') != service or entry.get('tmdb') != show:
            continue
        media = entry.get('media')
        if media == 'resume':
            inside = entry.get('what') == 'ep' and (season is None or entry.get('season') == season)
        elif media in ('ep', 'season'):
            inside = season is None or (media == 'ep' and entry.get('season') == season)
        else:
            inside = wipes and media == 'rate' and entry.get('target') != 'movie'
        if inside:
            found.append(entry_id)
    return found


def _drop_covered(data, service, wide):
    """Take the covered entries out of data (inside _update). Returns those whose shown state is the opposite of the new change."""
    opposite = []
    for entry_id in _covered(data['entries'], service, wide):
        old = data['entries'].pop(entry_id)
        if old.get('media') in ('ep', 'season') and (old.get('op') == 'unwatch') != (wide.get('op') == 'unwatch'):
            opposite.append(old)
    return opposite


def _wide_extras(service, entry, body):
    """What a saved whole-show / whole-season change keeps besides its keys: the body exactly as the add-on sent it (the shapes differ between
    the add-ons and the date fields of these levels are not probed), and Simkl's 'completed' status route."""
    entry['body'] = json.loads(json.dumps(body))
    if service == 'simkl' and any(isinstance(n, dict) and n.get('to') for n in body.get('shows') or []):
        entry['via'] = 'add-to-list'


def _not_kept(service, state, name, what):
    _say(service, state, 'unsaved', f'This change was not saved: {name} is paused and {what}. It will not reach {name}.')
    return 'not_saved'


def _local_status(service, item):
    """The list the title is on in the local copy right now (Simkl only): what the send-time check may find unchanged. '' = none or unknown."""
    if service != 'simkl':
        return ''
    try:
        module = _overlay()
        return (module.local_status(service, item) or '') if module is not None else ''
    except Exception as exc:
        _log(f'{service} local status not read ({type(exc).__name__}: {exc})')
        return ''


def _local_watched(service, entry):
    """What the local copy of the service says about the item before a saved change is shown in it: 'watched', 'unwatched' or '' (not known,
    or not a service where unwatched marks are saved). Read before painting."""
    if service not in UNWATCH_SERVICES:
        return ''
    try:
        module = _overlay()
        return (module.local_watched(service, entry) or '') if module is not None else ''
    except Exception as exc:
        _log(f'{service} local watched state not read ({type(exc).__name__}: {exc})')
        return ''


def _capture_unwatch(service, key, entry_id, item, account, state, name, body=None):
    """An unwatched mark of ONE movie / episode while the service is paused. It shares its name with a saved watched mark of the same item, so
    the latest action wins: over a mark that was saved while the item was not watched (base 'unwatched') both cancel out and nothing is sent;
    over a mark saved while it was watched, the unwatch replaces it; over a mark saved by an older build (no base: what the service held is not
    known) the old rule stays: the mark is dropped and the change is not saved. 'base' of a new entry is what the local copy said before."""
    if not account:
        return _not_kept(service, state, name, 'the signed-in account could not be identified')
    now = time.time()
    entry = {'service': service, 'key': key, 'media': item['media'], 'op': 'unwatch', 'watched_at': _utc(now), 'queued_at': now,
             'rev': uuid.uuid4().hex, 'account': account, 'tries': 0}
    for field in ('tmdb', 'season', 'episode', 'anime_ids', 'anime_episode'):
        if field in item:
            entry[field] = item[field]
    wide = item['media'] in WIDE
    entry['base'] = '' if wide else _local_watched(service, entry)       # before anything is painted
    if wide:
        _wide_extras(service, entry, body)
    covered = []

    def put(data):
        data['entries'].pop(_resume_twin(entry_id), None)      # the unwatch takes the resume point away as well
        if wide:
            covered[:] = _drop_covered(data, service, entry)
        old = data['entries'].get(entry_id)
        if old is not None and old.get('op') == 'unwatch' and not wide:      # a repeated wide unwatch is the newer one: it replaces
            return 'again', old
        if old is not None:
            base = old.get('base')
            if wide:
                entry['base'] = ''                       # the local copy cannot say what the service holds for a whole show / season: never cancel
            elif service in LOOKED_UP and item['media'] != 'movie':
                entry['base'] = ''                       # Simkl episodes: the local copy cannot say what the service holds (a completed show or an anime has no episode list there,
                #                                          and TMDb Helper's copy may call such an episode unwatched), so never cancel or refuse: the lookup before the send decides
            elif base == 'unwatched':
                data['entries'].pop(entry_id, None)
                return 'cancelled', old
            elif base != 'watched':
                data['entries'].pop(entry_id, None)
                return 'unknown', old
            else:
                entry['base'] = 'watched'
        elif sum(1 for e in data['entries'].values() if e.get('service') == service) >= MAX_ENTRIES:
            return 'full', None
        data['entries'][entry_id] = entry
        return ('replaced' if old is not None else 'new'), old
    outcome = _update(put)
    if outcome is None:
        return 'ignored'
    result, old = outcome
    for stale in covered:
        _unpaint(service, stale)
    if result == 'full':
        _say(service, state, 'unsaved', f'This change was not saved: {MAX_ENTRIES} changes are already waiting for {name}.')
        return 'not_saved'
    if result in ('cancelled', 'unknown'):
        _unpaint(service, old)                           # the saved mark was shown as watched
        _log(f'{service} {key} unwatched: its saved mark was dropped ({"nothing to send" if result == "cancelled" else "older mark, state not known"})')
        if result == 'unknown':
            return _not_kept(service, state, name, 'removals are not kept')
        _say(service, state, 'saved', f'{name} is paused. This change is saved and will be sent when {name} answers again.')
        return 'saved'
    if result in ('new', 'replaced'):
        _log(f'{service} {key} saved (unwatched, was {entry["base"] or "not known"} locally)')
        _say(service, state, 'saved', f'{name} is paused. This change is saved and will be sent when {name} answers again.')
    _paint(service, entry)
    return 'saved'


def _capture_list(service, list_name, adding, body, account, state, name, to=None, leaving=None):
    """A watchlist / collection write while the service is paused: the add or the removal of ONE movie or show is saved (the latest action on
    the title wins); a change of several items, and a removal from a list where removals are not kept, are not."""
    verdict, item = _parse_list(body)
    if verdict is None:
        return 'ignored'
    if verdict == 'bulk':
        if not adding:
            _drop_list_adds(service, _titles(body), list_name)
        return _not_kept(service, state, name, 'list changes of several items are not kept')
    if not adding and (service, list_name) not in REMOVAL_LISTS and not list_name.startswith('custom:'):
        _drop_list_adds(service, _titles(body), list_name)
        return _not_kept(service, state, name, 'removals are not kept')
    if not account:
        return _not_kept(service, state, name, 'the signed-in account could not be identified')
    now = time.time()
    key = _list_key(list_name, item['target'], item['tmdb'])
    entry_id = f'{service}|{key}'
    entry = {'service': service, 'key': key, 'media': 'list', 'list': list_name, 'target': item['target'], 'tmdb': item['tmdb'],
             'watched_at': _utc(now), 'queued_at': now, 'rev': uuid.uuid4().hex, 'account': account, 'tries': 0}
    if not adding:
        entry['op'] = 'remove'
        if leaving:
            entry['leaving'] = leaving                       # the Simkl status the title is taken off (hold, dropped); none = Plan to Watch
    else:
        if to and to != DEFAULT_STATUS.get(service):
            entry['to'] = to                                 # a status other than Plan to Watch: the exact word that was sent
        known = _read()['entries'].get(entry_id)
        if service == 'simkl' and (known is None or known.get('op') == 'remove'):
            entry['base'] = _local_status(service, entry)    # read before the local copy is painted

    def put(data):
        old = data['entries'].get(entry_id)
        if old is not None and old.get('op') == entry.get('op') and old.get('leaving') == entry.get('leaving'):
            if adding and (old.get('to') or '') != (entry.get('to') or ''):
                if old.get('to') in DROP_WORDS and entry.get('to') in DROP_WORDS:
                    alts = old.setdefault('alts', [])        # the add-on's second try with the other word for Dropped: kept as the fallback
                    if entry['to'] not in alts:
                        alts.append(entry['to'])
                    return 'again'
                if 'base' in old:
                    entry['base'] = old['base']              # what the title was on before the FIRST saved change
                data['entries'][entry_id] = entry            # another status for the title: the latest one wins
                return 'new'
            return 'again'
        if old is None and sum(1 for e in data['entries'].values() if e.get('service') == service) >= MAX_ENTRIES:
            return 'full'
        data['entries'][entry_id] = entry                  # the latest action on the title replaces an earlier saved one (an add, or a removal)
        return 'new'
    result = _update(put)
    if result is None:
        return 'ignored'
    if result == 'full':
        _say(service, state, 'unsaved', f'This change was not saved: {MAX_ENTRIES} changes are already waiting for {name}.')
        return 'not_saved'
    if result == 'new':
        what = f'status {entry["to"]}' if adding and entry.get('to') else f'{"add to" if adding else "removal from"} the {leaving or list_name}{"" if not leaving else " list"}'
        _log(f'{service} {key} saved ({what})')
        _say(service, state, 'saved', f'{name} is paused. This change is saved and will be sent when {name} answers again.')
    _paint(service, entry)
    return 'saved'


def _capture_status(service, body, account, state, name):
    """Simkl's add-to-list: a status of ONE movie / show is kept as the title's saved state (Plan to Watch, Hold, Dropped, Watching: the exact
    word that was sent), several items are refused with the notice. Any other status (completed) is ignored, and cancels a saved add of that title."""
    nodes = [n for group in ('movies', 'shows', 'anime') for n in (body.get(group) or []) if isinstance(n, dict)] \
        if isinstance(body, dict) else []
    if not nodes:
        return 'ignored'
    words = {n.get('to') for n in nodes}
    if words == {'completed'} and not body.get('movies') and not body.get('anime') and len(nodes) == 1 and _tmdb(nodes[0]) \
            and 'seasons' not in nodes[0] and 'episodes' not in nodes[0]:
        _drop_list_adds(service, _titles(body))      # the later choice replaces a saved status of the show
        return _capture_completed(service, body, _tmdb(nodes[0]), account, state, name)
    if words <= set(SAVED_STATUSES['simkl']):
        result = _capture_list(service, 'watchlist', True, body, account, state, name, to=nodes[0].get('to'))
        _drop_watched_movies(service, _unwatching(body))     # after the add: it reads the local list before the watched mark goes
        return result
    cancelled = _drop_watched_movies(service, _unwatching(body))
    if _drop_list_adds(service, _titles(body)) or cancelled:
        return _not_kept(service, state, name, 'this kind of change is not kept')
    return 'ignored'


def _capture_completed(service, body, tmdb_id, account, state, name):
    """Simkl's way of setting a whole show watched (add-to-list 'completed'): saved as a whole-show watched mark."""
    if not account:
        return _not_kept(service, state, name, 'the signed-in account could not be identified')
    now = time.time()
    key = _key_of('show', tmdb_id)
    entry_id = f'{service}|{key}'
    entry = {'service': service, 'key': key, 'media': 'show', 'tmdb': tmdb_id, 'watched_at': _utc(now), 'queued_at': now,
             'rev': uuid.uuid4().hex, 'account': account, 'tries': 0, 'base': ''}
    _wide_extras(service, entry, body)
    covered = []

    def add(data):
        covered[:] = _drop_covered(data, service, entry)
        if entry_id not in data['entries'] and sum(1 for e in data['entries'].values() if e.get('service') == service) >= MAX_ENTRIES:
            return 'full'
        data['entries'][entry_id] = entry
        return 'new'
    result = _update(add)
    if result is None:
        return 'ignored'
    for stale in covered:
        _unpaint(service, stale)
    if result == 'full':
        _say(service, state, 'unsaved', f'This change was not saved: {MAX_ENTRIES} changes are already waiting for {name}.')
        return 'not_saved'
    _log(f'{service} {key} saved (show)')
    _say(service, state, 'saved', f'{name} is paused. This change is saved and will be sent when {name} answers again.')
    _paint(service, entry)
    return 'saved'


def _tracking_statuses(body):
    """The status of every movie / show entry of a WeTrakr tracking write (an entry without one is a watched mark)."""
    if not isinstance(body, dict):
        return []
    return [n.get('status', 'watched') for group in ('movies', 'shows') for n in (body.get(group) or []) if isinstance(n, dict)]


def would_save(service):
    """True while a write to this service would be kept: the setting is on and the user was told about the pause. For a menu action that reads
    the service before it writes (the read cannot be made while paused, so the write would never be tried)."""
    try:
        return bool(service in SERVICES and not getattr(_local, 'bridge', 0) and enabled() and _announced(service)[0])
    except Exception:
        return False


def refuse_list_removal(service, target, tmdb_id, list_name='watchlist', leaving=None):
    """A removal that is not sent at all while the service is paused (it needs a read first, Simkl's Plan to Watch): save it from here (the
    request that would carry it is never made). Returns True when the service is paused with the queue on, whether it was saved or refused
    with a notice. Never raises."""
    try:
        if not would_save(service):
            return False
        group = LIST_TITLES.get(target)
        body = {group: [{'ids': {'tmdb': int(tmdb_id)}}]} if group else {}
        _, state = _announced(service)
        module = _overlay()
        account = (module.current_account(service) or '') if module is not None else ''
        result = _capture_list(service, list_name, False, body, account, state, api_limit.NAMES[service], leaving=leaving)
        if result == 'saved':
            _saved_at[service] = time.monotonic()
        else:
            _saved_at.pop(service, None)
        return True
    except Exception as exc:
        _log(f'removal not noted ({type(exc).__name__}: {exc})')
        return False


def _list_payload(service, entry):
    """The body that sends one saved watchlist / collection add, or (op 'remove') the removal of it."""
    group = LIST_TITLES[entry['target']]
    if is_custom(entry):
        return {group: [{'tmdb': entry['tmdb']}]}                      # lists/{id}/items/add and /remove: the flat shape
    if entry.get('op') == 'remove':
        if service == 'mdblist' and entry.get('list') not in ('collection', 'dropped'):
            return {group: [{'tmdb': entry['tmdb']}]}                  # watchlist/items/remove takes the flat shape, like the add
        extra = {'status': entry.get('leaving') or 'planning'} if service == 'wetrakr' else {}   # leaving: off On Hold / Dropped
        return {group: [{'ids': {'tmdb': entry['tmdb']}, **extra}]}
    if entry.get('list') == 'dropped':                                  # MDBList Drop Show (shows only, one way)
        return {group: [{'ids': {'tmdb': entry['tmdb']}, 'dropped_at': entry['watched_at'] + 'Z'}]}
    if service == 'mdblist':
        if entry.get('list') == 'collection':
            return {group: [{'ids': {'tmdb': entry['tmdb']}, 'collected_at': entry['watched_at'] + 'Z'}]}
        return {group: [{'tmdb': entry['tmdb']}]}
    if service == 'simkl':
        return {group: [{'ids': {'tmdb': entry['tmdb']}, 'to': entry.get('to') or 'plantowatch'}]}
    return {group: [{'ids': {'tmdb': entry['tmdb']}, 'status': entry.get('to') or 'planning'}]}


def list_payloads(service, entry):
    """The bodies to try, in order, for one saved add: Simkl's Dropped has two names (one per login), so a saved drop carries the other one as a fallback."""
    first = _list_payload(service, entry)
    if service != 'simkl' or not entry.get('alts'):
        return [first]
    group = LIST_TITLES[entry['target']]
    return [first] + [{group: [{'ids': {'tmdb': entry['tmdb']}, 'to': word}]} for word in entry['alts']]


LIST_PATHS = {'mdblist': {'watchlist': ('watchlist', 'items', 'add'), 'collection': ('sync', 'collection'), 'dropped': ('sync', 'dropped')},
              'simkl': {'watchlist': ('sync', 'add-to-list')}, 'wetrakr': {'watchlist': ('sync', 'tracking')}}


LIST_REMOVE_PATHS = {'mdblist': {'watchlist': ('watchlist', 'items', 'remove'), 'collection': ('sync', 'collection', 'remove'), 'dropped': ('sync', 'dropped', 'remove')},
                     'simkl': {'watchlist': ('sync', 'history', 'remove')}, 'wetrakr': {'watchlist': ('sync', 'tracking', 'remove')}}


def list_path(service, entry):
    """The parts of the address a saved add (or, op 'remove', a saved removal) is sent to."""
    if is_custom(entry):
        return ('lists', _custom_id(entry), 'items', 'remove' if entry.get('op') == 'remove' else 'add')
    paths = LIST_REMOVE_PATHS if entry.get('op') == 'remove' else LIST_PATHS
    return paths[service][entry.get('list') or 'watchlist']


def simkl_check_payload(entry):
    """Body of the lookup (POST /sync/watched, changes nothing) made before a saved Plan to Watch add is sent. The type is needed: a TMDb
    number names one movie and another show (live-probed 2026-11-29)."""
    return [{'tmdb': entry['tmdb'], 'type': 'movie' if entry['target'] == 'movie' else 'tv'}]


def simkl_list_check(reply, entry):
    """What the lookup says about a saved Plan to Watch add: None = send it, 'already' = it is there, 'conflict' = Simkl changed the title
    since (the add would move it, and unwatch a movie), 'unknown' = Simkl does not know the title, 'failed' = the answer cannot be read."""
    row = _one(reply)
    if row is None or 'result' not in row:
        return 'failed'
    if row.get('result') == 'not_found':
        return 'unknown'
    listed, watched = row.get('list'), str(row.get('last_watched_at') or '')
    if watched and watched[:19] > str(entry.get('watched_at') or '')[:19]:
        return 'conflict'
    wanted = entry.get('to') or 'plantowatch'
    if listed == wanted or (listed in DROP_WORDS and wanted in DROP_WORDS):
        return 'already'
    if listed:
        return None if listed == entry.get('base') else 'conflict'
    if row.get('result') is False and not watched:
        return None
    return None if entry.get('base') == 'completed' else 'conflict'


# The lists a Plan to Watch add takes a title off on WeTrakr (the same the menus ask about before they send one)
WETRAKR_CHECK_LISTS = {'movie': ('dropped',), 'show': ('watching', 'waiting', 'watched', 'hold', 'dropped')}


def wetrakr_list_check(get_list, entry):
    """The same for WeTrakr, with the client's get_list(path) -> (ok, rows): None = send it, 'conflict' = the title is on another list (the
    move was never asked about), 'failed' = a list could not be read, nothing is sent now."""
    kind = entry['target']
    if (entry.get('to') or 'planning') != 'planning':
        return None                      # hold / dropped: nothing says which list it was on when it was saved, the user's choice stands
    for status in WETRAKR_CHECK_LISTS[kind]:
        ok, rows = get_list(f'/sync/tracking/{status}/{kind}s')
        if not ok:
            return 'failed'
        if any(f'{((row or {}).get("ids") or {}).get("tmdb")}' == f'{entry["tmdb"]}' for row in rows):
            return 'conflict'
    return None


RESUME_PATH = ('scrobble', 'pause')


def resume_payload(entry):
    """The body of the pause that sends one saved resume point (the add-on's own, with the position it had)."""
    return json.loads(json.dumps(entry['body']))


UNWATCH_PATHS = {'mdblist': ('sync', 'watched', 'remove'), 'simkl': ('sync', 'history', 'remove'), 'wetrakr': ('sync', 'tracking', 'remove', 'all')}
UNRATE_PATHS = {'mdblist': ('sync', 'ratings', 'remove'), 'simkl': ('sync', 'ratings', 'remove'), 'wetrakr': ('sync', 'ratings', 'remove')}


def mark_path(entry):
    """The parts of the address of a saved watched mark that does not go to the service's usual one (Simkl 'completed'), else None."""
    return ('sync', 'add-to-list') if entry.get('via') == 'add-to-list' else None


def unwatch_path(service):
    """The parts of the address a saved unwatched mark is sent to."""
    return UNWATCH_PATHS[service]


def _unwatch_payload(entry, service='mdblist'):
    if entry['media'] == 'anime':                         # the body the add-ons themselves send for an anime episode (Simkl history/remove)
        return {'anime': [{'ids': dict(entry['anime_ids']), 'episodes': [{'number': entry['anime_episode']}]}]}
    ids = {'ids': {'tmdb': entry['tmdb']}}
    extra = {'status': 'watched'} if service == 'wetrakr' else {}
    if entry['media'] == 'movie':
        return {'movies': [{**ids, **extra}]}
    return {'shows': [{**ids, **extra, 'seasons': [{'number': entry['season'], 'episodes': [{'number': entry['episode']}]}]}]}


def playing_payload(entry):
    """Body of WeTrakr's DELETE /scrobble/playing (the paused row of the movie / episode, removed before the plays go): None for anything else."""
    if entry['media'] == 'movie':
        return {'movie': {'ids': {'tmdb': entry['tmdb']}}}
    if entry['media'] == 'ep':
        return {'show': {'ids': {'tmdb': entry['tmdb']}}, 'episode': {'season': entry['season'], 'number': entry['episode']}}
    return None


WATCHED_STAMPS = ('watched_at', 'season_watched_at', 'episode_watched_at')   # a removal moves only journal_at (live-checked for Seren 3.9.x): not a conflict
MDBLIST_STAMPS = {'watchlist': ('watchlisted_at',), 'collection': ('collected_at',), 'dropped': ('dropped_at',)}
MDBLIST_ANY = WATCHED_STAMPS + ('watchlisted_at', 'collected_at', 'rated_at', 'dropped_at', 'paused_at', 'episode_paused_at', 'list_updated_at')
SIMKL_RESUME = {'movies': ('playback', 'completed'), 'tv_shows': ('playback', 'watching', 'completed'), 'anime': ('playback', 'watching', 'completed')}
# Simkl's account-wide stamps (shows and anime) that stop a saved whole-show change: a newer one may be this show's, and neither call can be undone
# (key names live-probed read-only 2026-11-30; 'notinteresting' is the word of the other Dropped login, whose stamps could not be probed)
SIMKL_SHOW = {'show_unwatch': ('rated_at', 'plantowatch', 'watching', 'completed', 'hold', 'dropped', 'notinteresting', 'removed_from_list'),
              'show_complete': ('plantowatch', 'hold', 'dropped', 'notinteresting')}
WETRAKR_KINDS = ('movies', 'shows', 'episodes')
# what an unwatch of WeTrakr takes away from a title (the plays, every list: remove/all) can be changed elsewhere by these; a removal (last_tracking_removed_at) is no conflict
WETRAKR_TRACKING = ('last_tracking_watched_at', 'last_tracking_planning_at', 'last_tracking_watching_at', 'last_tracking_waiting_at', 'last_tracking_dropped_at', 'last_tracking_hold_at')


def watched_stamp(activities):
    """The newest watched stamp of the reply of GET sync/last_activities as 'YYYY-MM-DDTHH:MM:SS' (UTC), '' when MDBList never recorded one,
    None when the reply cannot be used (not a dict, or none of the stamps is named in it)."""
    if not isinstance(activities, dict) or not any(k in activities for k in WATCHED_STAMPS):
        return None
    values = [str(activities.get(k)).replace(' ', 'T')[:19] for k in WATCHED_STAMPS if activities.get(k)]
    return max(values) if values else ''


def stamp_kind(service, entry):
    """Which activity stamp the send of a saved entry depends on: 'watched' (an unwatched mark, MDBList / WeTrakr), 'watchlist' / 'collection'
    (a removal from that MDBList list), or '' (no stamp: Simkl is looked up per title, WeTrakr Plan to Watch removals and un-rates are idempotent)."""
    if entry.get('media') == 'resume':
        return 'resume_' + ('movie' if entry.get('what') == 'movie' else 'ep')
    if service == 'simkl' and entry.get('media') == 'show':
        if entry.get('op') == 'unwatch':
            return 'show_unwatch'                 # history/remove of a show wipes its list, history and rating there
        return 'show_complete'                # a whole show set watched: add-to-list 'completed' (both add-ons since 3.9.278 / 7.5.96, moves it off its list; a bare-show sync/history did NOT move a show off Plan to Watch / Hold / Dropped, probed 2026-12-01, so Seren sent nothing for those, and an older saved entry still carries that body)
    if service not in ('mdblist', 'wetrakr'):
        return ''
    if entry.get('op') == 'unwatch':
        return 'watched'
    if service == 'mdblist' and entry.get('media') == 'list' and entry.get('op') == 'remove' and not is_custom(entry):
        return entry.get('list') or 'watchlist'
    return ''


def stamp_value(service, activities, kind):
    """The newest stamp of that kind in the reply of last_activities as 'YYYY-MM-DDTHH:MM:SS' (UTC), '' when the service never recorded one,
    None when the reply cannot be used."""
    if not isinstance(activities, dict):
        return None
    if kind.startswith('resume_'):
        return _resume_stamp(service, activities, kind)
    if kind in SIMKL_SHOW:
        nodes = [activities.get(d) for d in ('tv_shows', 'anime')]
        if service != 'simkl' or not any(isinstance(n, dict) and any(k in n for k in SIMKL_SHOW[kind]) for n in nodes):
            return None                           # none of the stamps is named: never read that as "nothing changed"
        return _stamp_dates(n.get(k) for n in nodes if isinstance(n, dict) for k in SIMKL_SHOW[kind])
    if service == 'wetrakr':
        if kind != 'watched':
            return None
        nodes = [activities.get(k) for k in WETRAKR_KINDS]
        if not any(isinstance(n, dict) and 'last_tracking_watched_at' in n for n in nodes):
            return None
        values = [str(n[k]).replace(' ', 'T')[:19] for n in nodes if isinstance(n, dict) for k in WETRAKR_TRACKING if n.get(k)]
        return max(values) if values else ''
    if kind == 'watched':
        return watched_stamp(activities)
    keys = MDBLIST_STAMPS.get(kind)
    if not keys or not any(k in activities for k in MDBLIST_ANY):
        return None
    values = [str(activities.get(k)).replace(' ', 'T')[:19] for k in keys if activities.get(k)]
    return max(values) if values else ''


def _stamp_dates(values):
    found = [str(v).replace(' ', 'T')[:19] for v in values if v]
    return max(found) if found else ''


def _resume_stamp(service, activities, kind):
    """The newest stamp that makes a saved resume point out of date: a pause or a watch of anything, because these stamps cover the whole account
    (a title paused elsewhere since cannot be told from another title). '' = none ever recorded, None = the reply cannot be used."""
    if service == 'mdblist':
        if not any(k in activities for k in MDBLIST_ANY):
            return None
        return _stamp_dates(activities.get(k) for k in ('paused_at', 'episode_paused_at') + WATCHED_STAMPS)
    if service == 'wetrakr':
        nodes = [n for n in (activities.get(k) for k in WETRAKR_KINDS + ('seasons',)) if isinstance(n, dict)]
        if not any('last_tracking_watched_at' in n for n in nodes):
            return None
        return _stamp_dates(n.get(k) for n in nodes for k in WETRAKR_TRACKING + ('last_playback_at',))
    domains = ('movies',) if kind == 'resume_movie' else ('tv_shows', 'anime')
    if not any(isinstance(activities.get(d), dict) for d in ('movies', 'tv_shows', 'anime')):
        return None
    return _stamp_dates(n.get(k) for d in domains for n in [activities.get(d)] if isinstance(n, dict) for k in SIMKL_RESUME[d])


def resume_point_safe(activities, entry):
    """True when WeTrakr's paused row of a saved unwatched title may be deleted before the plays go: its playback stamp was read and is not newer than the
    user's action (a title started and paused on another device since keeps its newer resume point)."""
    if not isinstance(activities, dict):
        return False
    nodes = [activities.get(k) for k in WETRAKR_KINDS + ('seasons',)]
    if not any(isinstance(n, dict) and 'last_playback_at' in n for n in nodes):
        return False
    values = [str(n['last_playback_at']).replace(' ', 'T')[:19] for n in nodes if isinstance(n, dict) and n.get('last_playback_at')]
    return not values or max(values) <= _utc(entry.get('queued_at') or 0)


def pending_stamped(service):
    """The saved entries of a service whose send needs its activity stamps."""
    return [e for e in _read()['entries'].values() if e.get('service') == service and stamp_kind(service, e)]


def stamps_unreadable(service, activities):
    """True when an entry that waits needs a stamp that the reply of last_activities does not give: nothing is sent to the service in that run
    (what the run would send moves the stamps, and a retried removal would then look changed). A saved resume point is left out: it is the least
    valuable change, so a stamp it cannot read drops only itself (the sender) and never holds the marks."""
    return any(stamp_value(service, activities, stamp_kind(service, e)) is None for e in pending_stamped(service) if e.get('media') != 'resume')


def stamp_check(service, activities, entry):
    """Before a saved removal that depends on a stamp is sent: None = send it, 'conflict' = the item was changed on the service after the user's
    action (the service wins, not sent, the user is told), 'failed' = the answer cannot be read. activities is the reply of last_activities
    (MDBList: not counted against the daily limit; WeTrakr: one counted read per run). Stricter than for adds: a removal is not undone by a resend."""
    kind = stamp_kind(service, entry)
    if not kind:
        return None
    stamp = stamp_value(service, activities, kind)
    if stamp is None:
        return 'failed'
    return 'conflict' if stamp and stamp > _utc(entry.get('queued_at') or 0) else None


def unwatch_check(activities, entry):
    """Before a saved unwatched mark is sent (MDBList): None = send it, 'conflict' = something was watched on the service after the user's action
    (a movie, season or episode stamp is newer: the service wins, not sent, the user is told), 'failed' = the answer cannot be read. activities
    is the reply of GET sync/last_activities (not counted against the daily limit). Stricter than for watched marks, because a removal is not
    undone by a resend."""
    stamp = watched_stamp(activities)
    if stamp is None:
        return 'failed'
    return 'conflict' if stamp and stamp > _utc(entry.get('queued_at') or 0) else None


def simkl_lookup(entry):
    """(body, params) of the lookup POST sync/watched (changes nothing) made before a saved Simkl unwatched mark is sent. An episode is looked up
    through its show with extended=episodes: the reply then carries the episode's own watched flag and date (the per-episode form of the
    lookup answers with the SHOW's last watched date; live-probed 2026-11-30). The ids and numbers are the saved ones, never derived again
    (Simkl's numbering differs from TMDb's for some shows)."""
    if entry['media'] == 'movie':
        return [{'tmdb': entry['tmdb'], 'type': 'movie'}], {}
    if entry['media'] == 'anime':
        return [{'ids': dict(entry['anime_ids'])}], {'extended': 'episodes'}
    return [{'tmdb': entry['tmdb'], 'type': 'tv'}], {'extended': 'episodes'}       # an episode, a season or a whole show


def _simkl_episode(row, entry):
    """The episode node {'number', 'watched', 'last_watched_at'} of a lookup reply for the saved episode, or None (not found, or not unique)."""
    wanted = entry.get('anime_episode') if entry['media'] == 'anime' else entry.get('episode')
    found = []
    for season in row.get('seasons') or []:
        if not isinstance(season, dict):
            continue
        if entry['media'] == 'ep' and season.get('number') != entry.get('season'):
            continue                      # an anime entry is one cour: its episodes are numbered inside it (season 1)
        for node in season.get('episodes') or []:
            if isinstance(node, dict) and node.get('number') == wanted:
                found.append(node)
    return found[0] if len(found) == 1 else None


def _simkl_wide_check(row, entry):
    """A saved whole-season / whole-show unwatch against the lookup row (extended=episodes): 'already' = nothing in it is watched there,
    'conflict' = something in it was watched after the user's action, 'unknown' = the reply has no episodes to compare, None = send it."""
    if row.get('result') is False:
        return 'already'
    queued = _utc(entry.get('queued_at') or 0)
    if entry['media'] == 'show' and str(row.get('last_watched_at') or '')[:19] > queued:
        return 'conflict'
    seasons = [s for s in row.get('seasons') or [] if isinstance(s, dict)
               and (entry['media'] == 'show' or s.get('number') == entry.get('season'))]
    nodes = [n for s in seasons for n in s.get('episodes') or [] if isinstance(n, dict)]
    if not nodes or any(not isinstance(n.get('watched'), bool) for n in nodes):
        return 'unknown'                              # never send a removal that cannot be compared
    watched = [n for n in nodes if n['watched']]
    if not watched:
        return 'already'
    return 'conflict' if any(str(n.get('last_watched_at') or '')[:19] > queued for n in watched) else None


def simkl_unwatch_check(reply, entry):
    """Before a saved unwatched mark of a Simkl movie is sent (the lookup POST sync/watched, which changes nothing): None = send it (history/remove),
    'already' = the movie is not watched there (history/remove would only wipe a list or a rating), 'conflict' = watched again since, 'unknown' = Simkl
    does not know the title, 'failed' = the answer cannot be read."""
    row = _one(reply)
    if row is None or 'result' not in row:
        return 'failed'
    if row.get('result') == 'not_found':
        return 'unknown'
    if entry.get('media') in WIDE:
        return _simkl_wide_check(row, entry)
    if entry.get('media') in ('ep', 'anime'):          # one episode: its own flag and date (from extended=episodes)
        if row.get('result') is False:
            return 'already'                           # the title is not in the library at all: nothing to take away
        node = _simkl_episode(row, entry)
        if node is None or not isinstance(node.get('watched'), bool):
            return 'unknown'                           # the asked-for episode is not in the reply: never send a removal that cannot be matched
        if not node['watched']:
            return 'already'
        when = str(node.get('last_watched_at') or '')
        return 'conflict' if when and when[:19] > _utc(entry.get('queued_at') or 0) else None
    stamp = str(row.get('last_watched_at') or '')
    if stamp and stamp[:19] > _utc(entry.get('queued_at') or 0):
        return 'conflict'
    return None if (stamp or row.get('list') == 'completed') else 'already'


def simkl_removal_check(rows, entry):
    """Before a saved removal from Simkl's Plan to Watch is sent: rows = the list GET sync/all-items/<type>/plantowatch (the shows list and the
    anime list are both read for a show), each row {'movie' | 'show': {'ids': ...}, 'user_rating', 'last_watched_at', 'watched_episodes_count'}.
    None = send it (history/remove: the title has no history and no rating, so it takes only the list status), 'already' = it is not on that
    list, 'conflict' = it has history or a rating now (history/remove would wipe them), 'failed' = the answer cannot be read."""
    if not isinstance(rows, list):
        return 'failed'
    for row in rows:
        node = (row or {}).get('movie') or (row or {}).get('show') or {}
        if f'{(node.get("ids") or {}).get("tmdb")}' != f'{entry["tmdb"]}':
            continue
        if row.get('user_rating') is not None or row.get('last_watched_at') or row.get('watched_episodes_count'):
            return 'conflict'
        return None
    return 'already'


def simkl_off_check(rows, entry):
    """Before a saved 'Remove from hold / dropped' is sent: rows = the whole library of the title's type, every status (GET sync/all-items/<type>/;
    never a status filter: asked with the word the sign-in does not use, Simkl answers the whole library). It decides what the menu decides,
    except that it cannot ask: None = send history/remove, 'watching' = a show with history or a rating leaves the list by becoming Watching
    (history/remove would wipe them), 'already' = it is not on that list, 'conflict' = it was put on the list after the user's action, or it is
    a movie that has a rating or a watch date, 'failed' = the answer cannot be read."""
    if not isinstance(rows, list):
        return 'failed'
    wanted = entry.get('leaving')
    for row in rows:
        node = (row or {}).get('movie') or (row or {}).get('show') or {}
        if f'{(node.get("ids") or {}).get("tmdb")}' != f'{entry["tmdb"]}':
            continue
        status = row.get('status')
        if not status:
            return 'failed'
        if status != wanted and not (status in DROP_WORDS and wanted in DROP_WORDS):
            return 'already'
        added = str(row.get('added_to_watchlist_at') or '').replace(' ', 'T')[:19]
        if added and added > _utc(entry.get('queued_at') or 0):
            return 'conflict'
        if entry.get('target') != 'movie':
            clean = row.get('watched_episodes_count') == 0 and row.get('last_watched_at') is None and row.get('user_rating') is None
            return None if clean else 'watching'
        return 'conflict' if row.get('user_rating') is not None or row.get('last_watched_at') else None
    return 'already'


def simkl_keep_payload(entry):
    """The add-to-list body that takes a show with history off hold / dropped without losing it."""
    return {LIST_TITLES[entry['target']]: [{'ids': {'tmdb': entry['tmdb']}, 'to': 'watching'}]}


def removal_outcome(service, data, lenient=False):
    """The answer of a removal (an unwatched mark, a removed rating, a removal from a list) of MDBList or Simkl: 'ok' = something was taken away,
    'already' = there was nothing to take away, 'unknown' = the title is not known, 'failed' = not understood. lenient: an answer of MDBList
    without a `removed` object counts as done (the reply of its watchlist removal is not documented; only its not_found counts are read)."""
    if not isinstance(data, dict):
        return 'failed'
    if lenient and data.get('error'):
        return 'failed'
    if service == 'simkl':
        deleted, missing = data.get('deleted'), data.get('not_found')
        if isinstance(deleted, dict) and any(deleted.get(k) for k in ('movies', 'shows', 'episodes', 'anime')):
            return 'ok'
        if isinstance(missing, dict) and any(missing.get(k) for k in ('movies', 'shows', 'episodes', 'anime')):
            return 'unknown'
        return 'already' if isinstance(deleted, dict) else 'failed'
    removed = data.get('removed')
    if not isinstance(removed, dict):
        if not lenient:
            return 'failed'
        missing = data.get('not_found') or data.get('notFound')
        return 'unknown' if isinstance(missing, dict) and any(missing.values()) else 'ok'
    return 'ok' if any(removed.get(k) for k in ('movies', 'shows', 'seasons', 'episodes')) else 'already'


def pending_list_checks(service):
    """The saved removals from own lists: their send needs the user's lists to be read (GET lists/user)."""
    if service != 'mdblist':
        return []
    return [e for e in _read()['entries'].values() if e.get('service') == service and e.get('op') == 'remove' and is_custom(e)]


def custom_check(lists, entry):
    """Before a saved removal from an own MDBList list is sent: lists = the reply of GET lists/user, read before the first send of the run (every
    add or removal moves a list's own stamp, one that changes nothing included; the account-wide list_updated_at also moves when a dynamic list
    refreshes itself, so it is not used; live-probed 2026-11-30). None = send it, 'conflict' = that list changed after the user's action (the
    service wins), 'unknown' = the list is gone, 'later' = it cannot be read now (this entry waits, no try is counted, the others go on)."""
    if not isinstance(lists, list):
        return 'later'
    for row in lists:
        if not isinstance(row, dict) or str(row.get('id')) != _custom_id(entry):
            continue
        stamp = str(row.get('last_updated_at') or '').replace(' ', 'T')[:19]
        if len(stamp) < 19:
            return 'later'
        return 'conflict' if stamp > _utc(entry.get('queued_at') or 0) else None
    return 'unknown'


def custom_outcome(data, entry):
    """The answer of POST lists/{id}/items/add|remove (counts per type; live-probed 2026-11-30). A removal answers not_found for a title that is not
    on the list: that is 'already'."""
    if entry.get('op') == 'remove':
        return removal_outcome('mdblist', data)
    if not isinstance(data, dict):
        return 'failed'

    def some(name):
        value = data.get(name)
        return any(value.values()) if isinstance(value, dict) else bool(value)
    if some('added'):
        return 'ok'
    if some('existing'):
        return 'already'
    return 'unknown' if some('not_found') else 'failed'


# ── The names of the own lists ───────────────────────────────────────────────────────────────────
# While MDBList is paused the picker cannot read the user's lists, so without a saved copy no change to one could be chosen.

def _lists_path():
    return os.path.join(api_limit._folder(), 'api_limit_mdblist_lists.json')


def _remember_lists(rows, account):
    """Keep id and name of the own static lists the picker has just read, with who they belong to (only while the queue is on)."""
    if not account:
        return
    data = {'account': account, 'lists': [{'id': r.get('id'), 'name': r.get('name') or ''} for r in rows
                                          if isinstance(r, dict) and r.get('id') and not r.get('dynamic')]}
    path = _lists_path()
    temp = f'{path}.{os.getpid()}.{int(time.time() * 1000)}.tmp'
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(temp, 'w', encoding='utf-8') as handle:
            json.dump(data, handle)
        os.replace(temp, path)
    except OSError as exc:
        _log(f'list names not kept ({type(exc).__name__})')


def _remembered_lists(account):
    try:
        with open(_lists_path(), 'r', encoding='utf-8') as handle:
            data = json.load(handle)
        if not same_account(data.get('account'), account):
            return []
        return [r for r in data.get('lists') or [] if isinstance(r, dict) and r.get('id')]
    except (OSError, ValueError, AttributeError):
        return []


def custom_lists_for_picker(live, account_of, allow_saved=True):
    """(rows, saved) for a list picker. live = the own static lists just read, or None when the read failed; account_of() = who is signed in.
    A good read is remembered. A failed one gives the remembered names (saved True) only while a change to a list would be kept, only for
    the same account and only where the caller allows it (adding and removing; not renaming or deleting a list). Never raises."""
    try:
        if live is not None:
            if enabled():
                _remember_lists(live, account_of())
        elif allow_saved and would_save('mdblist'):
            rows = _remembered_lists(account_of())
            if rows:
                _log(f'MDBList is paused: the picker offers the {len(rows)} list name(s) read before')
                return rows, True
    except Exception as exc:
        _log(f'list names not available ({type(exc).__name__}: {exc})')
    return live, False


def unwatch_outcome(data):
    """The answer of POST sync/watched/remove: 'ok' = something was taken away, 'already' = there was nothing to take away, 'failed' = not understood."""
    return removal_outcome('mdblist', data)


def build_payload(service, entry):
    """The body that sends one saved change, dated when the user made it where the service takes a date."""
    if entry.get('media') in WIDE:
        return json.loads(json.dumps(entry['body']))          # as it was sent
    if entry.get('op') == 'unwatch':
        return _unwatch_payload(entry, service)
    if entry['media'] == 'rate':
        return _rating_payload(service, entry)
    if entry['media'] == 'list':
        return _list_payload(service, entry)
    when = entry['watched_at']
    stamp = when + ('.000Z' if service == 'wetrakr' else 'Z')
    date_field = 'tracked_at' if service == 'wetrakr' else 'watched_at'
    extra = {'status': 'watched'} if service == 'wetrakr' else {}
    top = {'allow_rewatch': False} if service == 'wetrakr' else {}
    if entry['media'] == 'movie':
        return {**top, 'movies': [{'ids': {'tmdb': entry['tmdb']}, **extra, date_field: stamp}]}
    if entry['media'] == 'anime':
        return {'anime': [{'ids': dict(entry['anime_ids']), 'episodes': [{'number': entry['anime_episode'], date_field: stamp}]}]}
    return {**top, 'shows': [{'ids': {'tmdb': entry['tmdb']}, **extra, 'seasons': [
        {'number': entry['season'], 'episodes': [{'number': entry['episode'], date_field: stamp}]}]}]}


# ── Saving ───────────────────────────────────────────────────────────────────────────────────────

def _announced(service):
    """The pause is one the user was told about (a daily limit or a long wait) and has not run out."""
    state = api_limit.load(service)
    return bool(state.get('restore_pending')) and api_limit.blocked_until(service) > 0, state


def _say(service, state, flag, message):
    """One notice per pause and kind (flag), kept in the file so every process shares it."""
    pause = str(state.get('pause_id') or state.get('blocked_until') or '')

    def change(data):
        meta = data['meta'].setdefault(service, {})
        if meta.get('pause') != pause:
            meta.clear()
            meta['pause'] = pause
        if meta.get(flag):
            return False
        meta[flag] = True
        return True
    if _update(change):
        shown = api_limit._notify(f'{api_limit.ADDON_NAME}: {api_limit.NAMES[service]}', message,
                                  service=service, until=api_limit.blocked_until(service))
        if shown and flag == 'saved':
            _popup_at[service] = time.monotonic()   # only a pop-up really shown


_saved_at = {}                    # service -> time of the last change saved in this process (the add-on's own "failed" message asks)
_popup_at = {}                    # service -> time this process showed the pause's "This change is saved" pop-up


def saved_popup_just_shown(service, seconds=10):
    """True when this process showed the "saved" pop-up of the pause a moment ago: a caller's own "saved" line would only repeat it."""
    at = _popup_at.get(service)
    return at is not None and 0 <= time.monotonic() - at <= seconds


def saved_recently(service, seconds=30):
    """True when a change for this service was saved a moment ago in this process: the caller's own 'failed' message would contradict the
    'saved' notice, so it is left out. A later write that was not saved clears this, so its own 'failed' message shows."""
    at = _saved_at.get(service)
    return at is not None and 0 <= time.monotonic() - at <= seconds


def capture(service, method, url, body, params=None, account=''):
    """Called when a write to a watch service did not go out because of a request limit. Returns 'saved', 'not_saved' or 'ignored'.
    Never raises."""
    _local.resume_saved = False
    try:
        result = _capture(service, method, url, body, params, account)
    except Exception as exc:
        _log(f'not saved ({type(exc).__name__}: {exc})')
        return 'ignored'
    if result == 'saved':
        if not getattr(_local, 'resume_saved', False):      # a resume point is no menu action: it must not hide a menu's own 'failed' message
            _saved_at[service] = time.monotonic()
    elif result == 'not_saved' or _another_write(service, method, url):
        _saved_at.pop(service, None)
    return result


def _another_write(service, method, url):
    """True for a write to a known change address that is a change of its own: not another shape of the play being sent (logical), not a
    bridge push, and not a POST that only reads."""
    try:
        if getattr(_local, 'logical', None) or getattr(_local, 'bridge', 0) or str(method).upper() != 'POST':
            return False
        route = api_limit._route(url)
        return _kind(service, route) not in (None, 'pause')
    except Exception:
        return False


def _names_tmdb(body):
    """True when any movie, show or anime entry of a body carries a TMDb id."""
    return any(_tmdb(n) for group in ('movies', 'shows', 'anime') for n in (body.get(group) or []))


def _capture_rating(service, kind, body, account, state, name):
    """A rating write while the service is paused: one rating is saved (the latest action for the item wins: a rating, or its removal), a rating
    of several items is refused with a notice."""
    verdict, item = _parse_rating(body, remove=(kind == 'unrate'))
    if verdict is None:
        return 'ignored'
    if verdict == 'item' and service == 'simkl' and item['target'] not in ('movie', 'show'):
        return 'ignored'                       # the add-on does not rate seasons or episodes on Simkl
    if verdict == 'bulk':
        _say(service, state, 'unsaved', f'This change was not saved: {name} is paused and ratings of several items are not kept. It will not reach {name}.')
        return 'not_saved'
    key = _rating_key(item)
    entry_id = f'{service}|{key}'
    if not account:
        _say(service, state, 'unsaved', f'This change was not saved: {name} is paused and the signed-in account could not be identified. '
                                        f'It will not reach {name}.')
        return 'not_saved'
    now = time.time()
    entry = {'service': service, 'key': key, 'media': 'rate', 'target': item['target'], 'tmdb': item['tmdb'],
             'watched_at': item.get('date') or _utc(now), 'queued_at': now, 'rev': uuid.uuid4().hex, 'account': account, 'tries': 0}
    if kind == 'unrate':
        entry['op'] = 'unrate'
    else:
        entry['rating'] = item['rating']
    for field in ('season', 'episode'):
        if field in item:
            entry[field] = item[field]
    if entry['watched_at'] > _utc(now):
        entry['watched_at'] = _utc(now)

    def put(data):
        old = data['entries'].get(entry_id)
        if old is None and sum(1 for e in data['entries'].values() if e.get('service') == service) >= MAX_ENTRIES:
            return 'full'
        data['entries'][entry_id] = entry      # the latest action on the item replaces an earlier saved one (a rating, or its removal)
        return 'again' if old is not None and old.get('op') == entry.get('op') else 'new'
    result = _update(put)
    if result is None:
        return 'ignored'
    if result == 'full':
        _say(service, state, 'unsaved', f'This change was not saved: {MAX_ENTRIES} changes are already waiting for {name}.')
        return 'not_saved'
    if result == 'new':
        _log(f'{service} {key} saved ({"rating removed" if kind == "unrate" else "rating " + str(item["rating"])})')
        _say(service, state, 'saved', f'{name} is paused. This change is saved and will be sent when {name} answers again.')
    _paint(service, entry)
    return 'saved'


def _capture_resume(service, kind, body, params, account, state, name):
    """A resume point (a pause, or a stop below the finished-play percent) of ONE movie / episode while the service is paused. The latest one of
    a title replaces the earlier one. It is never saved next to a saved watched mark or unwatched mark of the same title (a finished play wins,
    and the order they would go out in is not kept), and a mark that is saved later drops it. Not shown anywhere (the player keeps its own)."""
    item = _parse_resume(body, kind, params)
    if item is None or not account:
        return 'ignored'
    base = _key_of(item['media'], item['tmdb'], item.get('season'), item.get('episode'))
    key = 'resume:' + base
    entry_id = f'{service}|{key}'
    now = time.time()
    entry = {'service': service, 'key': key, 'media': 'resume', 'what': item['media'], 'tmdb': item['tmdb'], 'progress': item['progress'],
             'body': _resume_body(body, item['progress']), 'watched_at': _utc(now), 'queued_at': now, 'rev': uuid.uuid4().hex,
             'account': account, 'tries': 0}
    for field in ('season', 'episode'):
        if field in item:
            entry[field] = item[field]

    def put(data):
        if f'{service}|{base}' in data['entries']:
            return 'blocked'
        old = data['entries'].get(entry_id)
        mine = [e for e in data['entries'].values() if e.get('service') == service]
        if old is None and (len(mine) >= MAX_ENTRIES or sum(1 for e in mine if e.get('media') == 'resume') >= MAX_RESUME):
            return 'full'
        data['entries'][entry_id] = entry
        return 'again' if old is not None else 'new'
    result = _update(put)
    if result is None:
        return 'ignored'
    if result in ('blocked', 'full'):
        _log(f'{service} {key} not saved ({"a mark of the same title is saved" if result == "blocked" else "the queue is full"})')
        return 'ignored'
    _local.resume_saved = True
    if result == 'new':
        _log(f'{service} {key} saved (resume point {item["progress"]}%)')
        _say(service, state, 'saved', f'{name} is paused. This change is saved and will be sent when {name} answers again.')
    return 'saved'


def _split(body):
    """A watched / unwatched write that names several items, as one body per item (each keeps the shape and the extra fields it was sent
    with): a movie, a whole show, one season, one episode, one anime episode. None when any part cannot be split off."""
    if not isinstance(body, dict):
        return None
    groups = [k for k in ('movies', 'shows', 'seasons', 'episodes', 'anime') if body.get(k)]
    if not groups or any(k not in ('movies', 'shows', 'anime') for k in groups):
        return None
    extras = {k: v for k, v in body.items() if k not in ('movies', 'shows', 'seasons', 'episodes', 'anime')}
    pieces = []
    for group in groups:
        if not isinstance(body[group], list):
            return None
        for node in body[group]:
            if not isinstance(node, dict):
                return None
            if group == 'shows' and 'seasons' in node:
                seasons = node['seasons']
                if not isinstance(seasons, list) or not seasons:
                    return None
                for season in seasons:
                    if not isinstance(season, dict):
                        return None
                    if 'episodes' not in season:
                        pieces.append(dict(extras, shows=[dict(node, seasons=[season])]))
                        continue
                    if not isinstance(season['episodes'], list) or not season['episodes']:
                        return None
                    pieces.extend(dict(extras, shows=[dict(node, seasons=[dict(season, episodes=[episode])])]) for episode in season['episodes'])
            elif group == 'anime':
                if not isinstance(node.get('episodes'), list) or not node['episodes']:
                    return None
                pieces.extend(dict(extras, anime=[dict(node, episodes=[episode])]) for episode in node['episodes'])
            else:
                pieces.append(dict(extras, **{group: [node]}))
    return pieces


def _capture_several(service, method, url, body, params, account, kind, route, state, name):
    """Several items in one watched / unwatched write: one saved entry each, all of them or none (a half-saved pick would be sent as if it were
    the whole). Returns None when this is not such a write (the caller then says it is not kept)."""
    if kind not in ('watched', 'remove') or (kind == 'remove' and service == 'wetrakr' and route != '/sync/tracking/remove/all'):
        return None
    pieces = _split(body)
    if not pieces or len(pieces) < 2 or any(_parse_watched(service, piece)[0] != 'item' for piece in pieces):
        return None
    if not account:
        return _not_kept(service, state, name, 'the signed-in account could not be identified')
    if len(pieces) > MAX_BULK:
        return _not_kept(service, state, name, f'a change of more than {MAX_BULK} items at once is not kept')
    if sum(1 for e in _read()['entries'].values() if e.get('service') == service) + len(pieces) > MAX_ENTRIES:
        _say(service, state, 'unsaved', f'This change was not saved: {MAX_ENTRIES} changes are already waiting for {name}.')
        return 'not_saved'
    before = {i: e.get('rev') for i, e in _read()['entries'].items()}
    for number, piece in enumerate(pieces):
        if _capture(service, method, url, piece, params, account) != 'saved':
            return _undo_several(service, state, name, before, number, len(pieces))
    _log(f'{service} {len(pieces)} items of one change saved')
    return 'saved'


def _undo_several(service, state, name, before, number, total):
    """One part of a several-item change was not saved: take out what the earlier parts saved, so nothing half of the pick is ever sent.
    Older saved changes that a part replaced or cancelled stay gone, as with a single change."""
    def change(data):
        added = [i for i, e in data['entries'].items() if e.get('service') == service and before.get(i, '') != e.get('rev')]
        return [data['entries'].pop(i) for i in added]
    removed = _update(change)
    for entry in removed or []:
        _unpaint(service, entry)
    _log(f'{service} part {number + 1} of {total} not saved: {len(removed or [])} taken out again'
         + ('' if removed is not None else ' (the queue file could not be changed)'))
    _say(service, state, 'unsaved', f'This change was not saved: {name} is paused and not all of its items could be kept. It will not reach {name}.')
    return 'not_saved'


def _capture(service, method, url, body, params, account):
    if service not in SERVICES or str(method).upper() != 'POST' or getattr(_local, 'bridge', 0):
        return 'ignored'
    kind = _kind(service, api_limit._route(url))
    if not kind or not enabled():
        return 'ignored'
    announced, state = _announced(service)
    if not announced:
        return 'ignored'
    name = api_limit.NAMES[service]
    if kind in ('rate', 'unrate'):
        return _capture_rating(service, kind, body, account, state, name)
    if kind in ('custom_add', 'custom_remove'):
        return _capture_list(service, _custom_list(api_limit._route(url)), kind == 'custom_add', body, account, state, name)
    if kind in LIST_ROUTES:
        list_name, adding = LIST_ROUTES[kind]
        return _capture_list(service, list_name, adding, body, account, state, name)
    if kind == 'status':
        return _capture_status(service, body, account, state, name)
    if kind == 'pause' or (kind == 'stop' and _parse_stop(body, params) is None):
        return _capture_resume(service, kind, body, params, account, state, name)
    cancelled = 0
    if service == 'wetrakr' and kind != 'stop':
        # one route for every list: the status of the entry says which. Plan to Watch is the watchlist; /remove/all takes the title off all
        statuses = _tracking_statuses(body)
        if api_limit._route(url) == '/sync/tracking/remove/all':
            _drop_list_adds(service, _titles(body))
        elif statuses and all(s == 'planning' for s in statuses):
            return _capture_list(service, 'watchlist', kind == 'watched', body, account, state, name)
        elif kind == 'watched' and statuses and all(s in SAVED_STATUSES['wetrakr'] for s in statuses):
            return _capture_list(service, 'watchlist', True, body, account, state, name, to=statuses[0])    # hold, dropped: saved
        elif kind == 'remove' and statuses and all(s in SAVED_STATUSES['wetrakr'] for s in statuses):
            return _capture_list(service, 'watchlist', False, body, account, state, name, leaving=statuses[0])   # off hold / dropped
        elif kind == 'watched' and statuses and all(s not in ('watched', 'planning') for s in statuses):
            cancelled = _drop_list_adds(service, _titles(body))      # watching, waiting ...: the later choice wins
    if service == 'simkl' and kind == 'remove':
        _drop_list_adds(service, _titles(body))       # history/remove clears the title's list status as well
    if service in ('simkl', 'wetrakr') and kind == 'watched':    # watched takes a movie off Plan to Watch: the later choice replaces the add
        _drop_list_adds(service, [t for t in _titles(_watched_nodes(body)) if t[0] == 'movie'])
    forced = getattr(_local, 'logical', None)
    if kind == 'stop':
        item = _parse_stop(body, params)
        if item is None:
            return 'ignored'
    else:
        verdict, item = _parse_watched(service, body)
        if verdict is None:
            return _not_kept(service, state, name, 'this kind of change is not kept') if cancelled else 'ignored'
        if verdict == 'item' and forced and item['media'] in WIDE:
            verdict = 'bulk'          # a whole show / season is never the play named by logical()
        if verdict == 'bulk' and forced and kind == 'watched' and not _names_tmdb(body):
            # the IMDb / TVDB retry of the play named by logical(): the same title, not a whole show
            return 'saved' if f'{service}|{forced}' in _read()['entries'] else 'ignored'
        if verdict == 'bulk':
            if not forced:
                several = _capture_several(service, method, url, body, params, account, kind, api_limit._route(url), state, name)
                if several is not None:
                    return several
            if kind == 'remove':
                _say(service, state, 'unsaved', f'This change was not saved: {name} is paused and removals are not kept. It will not reach {name}.')
            else:
                _say(service, state, 'unsaved', f'This change was not saved: {name} is paused and changes of several titles, seasons or '
                                                f'episodes at once are not kept. It will not reach {name}.')
            return 'not_saved'
    if forced:
        key = forced
    elif item['media'] == 'anime':
        key = 'anime:' + json.dumps(item['anime_ids'], sort_keys=True) + f':{item["anime_episode"]}'
    else:
        key = _key_of(item['media'], item['tmdb'], item.get('season'), item.get('episode'))
    entry_id = f'{service}|{key}'
    if kind == 'remove':
        if (item['media'] in UNWATCH_MEDIA.get(service, ()) and not forced
                and not (item['media'] == 'show' and getattr(_local, 'list_change', False))
                and (service != 'wetrakr' or api_limit._route(url) == '/sync/tracking/remove/all')):   # WeTrakr: /remove names one play, /remove/all is the unwatch
            return _capture_unwatch(service, key, entry_id, item, account, state, name, body)
        dropped = _update(lambda data: (data['entries'].pop(_resume_twin(entry_id), None), data['entries'].pop(entry_id, None))[1])
        removed = dropped is not None
        if dropped:
            _unpaint(service, dropped)
        _say(service, state, 'unsaved', f'This change was not saved: {name} is paused and removals are not kept. It will not reach {name}.')
        _log(f'{service} removal not saved{" (its saved mark was dropped)" if removed else ""}')
        return 'not_saved'
    if not account:
        _say(service, state, 'unsaved', f'This change was not saved: {name} is paused and the signed-in account could not be identified. '
                                        f'It will not reach {name}.')
        return 'not_saved'
    now = time.time()
    entry = {'service': service, 'key': key, 'media': item['media'], 'watched_at': item.get('date') or _utc(now),
             'queued_at': now, 'rev': uuid.uuid4().hex, 'account': account or '', 'tries': 0}
    for field in ('tmdb', 'season', 'episode', 'anime_ids', 'anime_episode'):
        if field in item:
            entry[field] = item[field]
    if entry['watched_at'] > _utc(now):
        entry['watched_at'] = _utc(now)             # never a date in the future
    wide = item['media'] in WIDE
    if wide:
        if kind != 'watched':
            return 'ignored'
        entry['base'] = ''
        _wide_extras(service, entry, body)
    else:
        entry['base'] = _local_watched(service, entry)  # what the local copy says before the mark is shown (an unwatch saved later needs it)
    covered = []

    def add(data):
        data['entries'].pop(_resume_twin(entry_id), None)      # a finished play wins: no resume point is left to send
        if wide:
            covered[:] = _drop_covered(data, service, entry)
        old = data['entries'].get(entry_id)
        if old is not None:
            if old.get('op') != 'unwatch' and not wide:
                return 'again'
            entry['base'] = '' if wide else old.get('base') or ''   # a watched mark after a saved unwatch: the service still holds what it held before both
            data['entries'][entry_id] = entry
            return 'replaced'
        if sum(1 for e in data['entries'].values() if e.get('service') == service) >= MAX_ENTRIES:
            return 'full'
        data['entries'][entry_id] = entry
        return 'new'
    result = _update(add)
    if result is None:
        return 'ignored'
    for stale in covered:
        _unpaint(service, stale)
    if result == 'full':
        _say(service, state, 'unsaved', f'This change was not saved: {MAX_ENTRIES} changes are already waiting for {name}.')
        return 'not_saved'
    if result in ('new', 'replaced'):
        _log(f'{service} {key} saved ({item["media"]})')
        _say(service, state, 'saved', f'{name} is paused. This change is saved and will be sent when {name} answers again.')
    _paint(service, entry)
    return 'saved'


# ── A newer change that did go out ───────────────────────────────────────────────────────────────

def _removed_keys(entries, service, body):
    """Ids of the saved watched marks a removal covers: a movie, or an episode, a season or a whole show with all its saved episodes."""
    found = []
    for group in ('movies', 'shows'):
        for node in (body.get(group) or []):
            tmdb_id = _tmdb(node)
            if not tmdb_id:
                continue
            if group == 'movies':
                found.append(f'{service}|movie:{tmdb_id}')
                continue
            for season in node.get('seasons') or [None]:
                if season is None:
                    prefixes = tuple(f'{service}|{p}:{tmdb_id}:' for p in ('ep', 'season', 'resume:ep'))
                    found.append(f'{service}|show:{tmdb_id}')
                    found.extend(i for i in entries if i.startswith(prefixes))
                    continue
                episodes = season.get('episodes') or []
                prefix = f'{service}|ep:{tmdb_id}:{season.get("number")}:'
                if episodes:
                    found.extend(prefix + str(e.get('number')) for e in episodes)
                else:
                    prefixes = (prefix, f'{service}|resume:ep:{tmdb_id}:{season.get("number")}:')
                    found.append(f'{service}|season:{tmdb_id}:{season.get("number")}')
                    found.extend(i for i in entries if i.startswith(prefixes))
    for node in body.get('anime') or []:
        ids = {k: v for k, v in (node.get('ids') or {}).items() if k in ('anilist', 'mal', 'anidb', 'kitsu', 'simkl') and v}
        for episode in node.get('episodes') or []:
            wanted = (ids, episode.get('number'))
            found.extend(i for i, e in entries.items() if e.get('service') == service and (e.get('anime_ids'), e.get('anime_episode')) == wanted)
    return found


def _broader(entries, service, body, removing):
    """Ids of the saved whole-show / whole-season changes that CONTAIN what a narrower write has just changed and go the other way: sent
    later, they would undo the newer change (a saved season mark over a live unwatch of one of its episodes, and the reverse)."""
    wanted = []
    for node in body.get('shows') or []:
        tmdb_id = _tmdb(node)
        if not tmdb_id:
            continue
        for season in node.get('seasons') or []:
            wanted.append(f'{service}|show:{tmdb_id}')
            if season.get('episodes'):
                wanted.append(f'{service}|season:{tmdb_id}:{season.get("number")}')
    return [i for i in wanted if i in entries and (entries[i].get('op') == 'unwatch') != removing]


def _superseded(entries, service, kind, route, body):
    """Ids of the saved changes that a write of this kind, which the service has just accepted, makes out of date."""
    if kind in ('rate', 'unrate'):
        verdict, item = _parse_rating(body, remove=(kind == 'unrate'))
        return [f'{service}|{_rating_key(item)}'] if verdict == 'item' else []
    if kind in LIST_ROUTES or kind in ('custom_add', 'custom_remove'):
        list_name = LIST_ROUTES[kind][0] if kind in LIST_ROUTES else _custom_list(route)
        return [f'{service}|{_list_key(list_name, target, tmdb_id)}' for target, tmdb_id, _ in _titles(body)]
    found = []
    titles = [f'{service}|{_list_key("watchlist", target, tmdb_id)}' for target, tmdb_id, _ in _titles(body)]
    if kind == 'status':                                     # Simkl's add-to-list: any status replaces a waiting Plan to Watch add
        completed = {'shows': [{'ids': {'tmdb': _tmdb(n)}} for n in body.get('shows') or []
                               if isinstance(n, dict) and n.get('to') == 'completed' and _tmdb(n)]}
        moved = [f'{service}|show:{_tmdb(n)}' for n in body.get('shows') or [] if isinstance(n, dict) and n.get('to') and _tmdb(n)]   # a saved show change would override it
        return titles + moved + [f'{service}|movie:{tmdb_id}' for tmdb_id in _unwatching(body)] + _removed_keys(entries, service, completed)
    if service == 'wetrakr':
        statuses = _tracking_statuses(body)
        if route == '/sync/tracking/remove/all':
            return titles + _removed_keys(entries, service, body) + _broader(entries, service, body, True)
        if statuses and all(s == 'planning' for s in statuses):
            return titles
        if kind == 'remove' and statuses and all(s in SAVED_STATUSES['wetrakr'] for s in statuses):
            return titles                                     # off On Hold / Dropped: plays and ratings stay
        if kind == 'watched' and statuses and all(s != 'watched' for s in statuses):
            return titles
    if kind == 'remove':
        if service == 'simkl':
            found.extend(titles)                             # history/remove clears the title's list status as well
        return found + _removed_keys(entries, service, body) + _broader(entries, service, body, True)
    if kind == 'watched':                                    # one title or many (a bridge pushes many at once)
        nodes = _watched_nodes(body)
        found = _removed_keys(entries, service, nodes) + _broader(entries, service, nodes, False)
        if service == 'wetrakr':                             # and a watched movie leaves Plan to Watch there
            found.extend(f'{service}|{_list_key("watchlist", target, tmdb_id)}' for target, tmdb_id, _ in _titles(nodes) if target == 'movie')
        return found
    return []


def went_out(service, method, url, body, params=None):
    """Called after a write the service accepted. A newer change is on the service, so an older saved one of the same thing must not be sent
    after it, whoever made the write: the user or a bridge push (which carries a change made on another service). Not for the sender's own
    writes. Only ever removes. Never raises."""
    try:
        if service not in SERVICES or str(method).upper() != 'POST' or getattr(_local, 'sending', False) or not isinstance(body, dict):
            return 0
        route = api_limit._route(url)
        kind = 'start' if route == '/scrobble/start' else _kind(service, route)
        if not kind or not pending(service):
            return 0
        if kind == 'start':                 # the title is being played again (the service drops its paused row): the saved resume point is out of date
            item = _parse_stop(dict(body, progress=100), {'min_progress': 1})
            wanted = [_resume_id(service, item)] if item and item['media'] in ('movie', 'ep') else []
        elif kind == 'stop':                  # a finished play takes a movie off Plan to Watch on WeTrakr (Simkl's send check sees it itself)
            item = _parse_stop(body, params)
            wanted = [f'{service}|{_list_key("watchlist", "movie", item["tmdb"])}'] if service == 'wetrakr' and item and item['media'] == 'movie' else []
            if item and item['media'] == 'ep':      # an episode was watched: a saved unwatch of its season / show must not take it away
                wanted += _broader(_read()['entries'], service, {'shows': [{'ids': {'tmdb': item['tmdb']}, 'seasons': [
                    {'number': item['season'], 'episodes': [{'number': item['episode']}]}]}]}, False)
            kept = item if item and item['media'] in ('movie', 'ep') else _parse_resume(body, 'stop', params)
            if kept:                        # a finished play leaves no resume point, a stop below it replaces the saved one
                wanted.append(_resume_id(service, kept))
        elif kind == 'pause':               # a pause that went out replaces the saved one of the title
            kept = _parse_resume(body, 'pause')
            wanted = [_resume_id(service, kept)] if kept else []
        else:
            wanted = _superseded(_read()['entries'], service, kind, route, body)
            wanted += [_resume_twin(i) for i in wanted if i.partition('|')[2].startswith(('movie:', 'ep:'))]   # a mark, an unwatch or a removal that went out
        if not wanted:
            return 0
        dropped = _update(lambda data: [i for i in wanted if data['entries'].pop(i, None) is not None]) or []
        for entry_id in dropped:
            _log(f'{entry_id} dropped: a newer change of it has reached the service')
        return len(dropped)
    except Exception as exc:
        _log(f'newer change not applied to the queue ({type(exc).__name__}: {exc})')
        return 0


# ── Sending ──────────────────────────────────────────────────────────────────────────────────────

def send_due(sender, services=SERVICES, limit=25):
    """Send what is saved for every service that is not paused. Called from the long-running loop (TMDb Helper's cron, Seren's maintenance),
    before that service's own sync. sender has account(service) -> marker or '' and send(service, entry) -> 'ok' | 'already' | 'failed' |
    'refused' (a limit again) | 'hold' (nothing can be sent to this service now, no try is counted) | 'later' (this entry cannot be
    checked now: it waits, no try is counted, the others are sent) | 'unknown' (not recognised by the service) |
    'conflict' (the service changed the title since, not sent).
    Returns {service: counts}. Never raises."""
    report = {}
    with bridge_run():            # a refused send must not save itself again
        _local.sending = True     # nor count as a newer change (went_out): the sender takes its own entries out itself
        try:
            for service in services:
                try:
                    counts = _send_service(sender, service, limit)
                except Exception as exc:
                    _log(f'sending to {service} failed ({type(exc).__name__}: {exc})')
                    continue
                if counts:
                    report[service] = counts
        finally:
            _local.sending = False
    return report


def _show_of(entry):
    """The show a saved change belongs to, for the order of sending: None for movies, anime-shaped entries and anything without a TMDb id."""
    media = entry.get('media')
    if (media in ('ep', 'season', 'show') or (media in ('rate', 'list') and entry.get('target') != 'movie')
            or (media == 'resume' and entry.get('what') == 'ep')):
        return entry.get('tmdb')
    return None


def _chained(entries, service):
    """The shows of this service whose saved changes must go in the order they were made: those with a whole-show or whole-season change (it
    covers or undoes the others, so a retried one must never be sent after a newer change)."""
    return {e.get('tmdb') for e in entries.values() if e.get('service') == service and e.get('media') in WIDE}


def _version(entry):
    """Which save of a title this is: a newer one under the same name differs."""
    return entry.get('rev'), entry.get('queued_at')


def _send_service(sender, service, limit):
    if not pending(service) or api_limit.blocked_until(service):
        return None
    counts = {'sent': 0, 'skipped': 0, 'expired': 0, 'left': 0, 'other_account': 0, 'changed': 0, 'gave_up': 0}
    unsent = []                   # dropped without being sent: their local mark is repaired by the next read of the service
    now = time.time()
    me = f'{os.getpid()}:{uuid.uuid4().hex[:12]}'     # one mark per run: inside Kodi every script has the same process id

    expired_marks = []                # expired entries other than resume points (their local mark is repaired by a re-read)

    def claim(data):
        mine, drop = [], []
        # one sender per service at a time: a second one would send the same changes, or later ones ahead of earlier ones
        busy = any(e.get('service') == service and now - float(e.get('claimed_at') or 0) < CLAIM_STALE for e in data['entries'].values())
        # the least-failed first (otherwise in the order saved), so entries that keep failing cannot stand in front of the others
        # (a removal from an own list goes first among them: an add this run sends to the same list would make it look changed in a later run)
        chains = _chained(data['entries'], service)
        heads, waiting = {}, set()          # per chained show: its oldest entry (the chain sorts where that one does); shows stopped in this run

        def rank(item):
            return int(item[1].get('tries') or 0), not (item[1].get('op') == 'remove' and is_custom(item[1]))
        for item in data['entries'].items():
            show = _show_of(item[1])
            if item[1].get('service') == service and show in chains:
                if show not in heads or float(item[1].get('queued_at') or 0) < float(heads[show][1].get('queued_at') or 0):
                    heads[show] = item

        place = {entry_id: number for number, entry_id in enumerate(data['entries'])}      # the order saved

        def order(item):
            show = _show_of(item[1]) if item[1].get('service') == service else None
            if show in heads:
                return rank(heads[show]) + (place[heads[show][0]], float(item[1].get('queued_at') or 0))
            return rank(item) + (place[item[0]], 0.0)
        for entry_id, entry in sorted(data['entries'].items(), key=order):
            if entry.get('service') != service:
                continue
            if now - float(entry.get('queued_at') or 0) > KEEP_SECONDS:
                drop.append(entry_id)
                if entry.get('media') != 'resume':
                    expired_marks.append(entry_id)
                continue
            show = _show_of(entry) if _show_of(entry) in chains else None
            if busy or now < float(entry.get('retry_at') or 0):
                if show is not None:
                    waiting.add(show)           # an earlier change of the show is not due: the later ones wait for it
                continue
            if show is not None and show in waiting:
                continue
            if len(mine) < limit:
                entry['claimed_at'], entry['claimed_by'] = now, me
                mine.append(entry_id)
        for entry_id in drop:
            data['entries'].pop(entry_id, None)
        if expired_marks:
            unsent.append('expired')
        return mine, len(drop)
    claimed = _update(claim)
    if not claimed:
        return None
    ids, counts['expired'] = claimed
    if not ids:
        if counts['expired']:
            counts['left'] = pending(service)
            reset = getattr(sender, 'reset_local', None)
            if reset and expired_marks:
                try:
                    reset(service)
                except Exception as exc:
                    _log(f'{service}: local copy not reset ({type(exc).__name__}: {exc})')
            _tell(service, counts)
            return counts
        return None
    account = sender.account(service)
    done, release, failed = [], [], []
    versions, in_a_row = {}, 0
    chains, held = _chained(_read()['entries'], service), set()        # held: shows whose earlier change did not go in this run
    for position, entry_id in enumerate(ids):
        entry = _read()['entries'].get(entry_id)
        if entry is None:
            continue
        versions[entry_id] = _version(entry)
        show = _show_of(entry) if _show_of(entry) in chains else None
        if show is not None and show in held:
            release.append(entry_id)            # waits for the earlier change of its show, no try counted
            continue
        mine = entry.get('account') or ''
        if not mine or not account or mine.split(':', 1)[0] != account.split(':', 1)[0]:
            release.append(entry_id)            # who is signed in cannot be compared now (different kinds of marker, or unreadable): kept, retried
            if show is not None:
                held.add(show)
            continue
        if mine != account:
            counts['other_account'] += 1
            if entry.get('media') != 'resume':
                unsent.append('other account')
            done.append(entry_id)               # made under another sign-in: never sent, dropped
            continue
        try:
            result = sender.send(service, entry)
        except Exception as exc:
            _log(f'sending {entry_id} failed ({type(exc).__name__}: {exc})')
            result = 'failed'
        in_a_row = in_a_row + 1 if result == 'failed' else 0
        if result in ('ok', 'already'):
            counts['sent' if result == 'ok' else 'skipped'] += 1
            done.append(entry_id)
        elif result == 'unknown':
            counts['skipped'] += 1
            if entry.get('media') != 'resume':
                unsent.append('not recognised')
            done.append(entry_id)
        elif result == 'conflict':
            counts['changed'] += 1
            if entry.get('media') != 'resume':
                unsent.append('changed on the service')
            done.append(entry_id)               # the service wins: never sent, dropped, the user is told
        elif result == 'later':
            release.append(entry_id)            # only this entry (and what follows it for the same show) waits
            if show is not None:
                held.add(show)
        elif result in ('refused', 'hold'):
            release.extend(i for i in ids[position:] if i not in release)      # 'hold': nothing is sent now and no try is counted
            break
        else:
            failed.append(entry_id)
            release.append(entry_id)
            if show is not None:
                held.add(show)
            if in_a_row >= STOP_AFTER_FAILURES:
                release.extend(i for i in ids[position + 1:] if i not in release)
                break

    def finish(data):
        def same(entry_id):
            """The entry that was taken, not a newer one saved under the same name while this one was being sent."""
            entry = data['entries'].get(entry_id)
            if entry is None or entry_id not in versions:
                return entry if entry is not None and entry.get('claimed_by') == me else None
            return entry if _version(entry) == versions[entry_id] else None
        for entry_id in done:
            if same(entry_id) is not None:
                data['entries'].pop(entry_id, None)
        for entry_id in release:
            entry = same(entry_id)
            if entry is None:
                continue
            entry.pop('claimed_at', None)
            entry.pop('claimed_by', None)
            if entry_id not in failed:
                continue
            tries = entry['tries'] = int(entry.get('tries') or 0) + 1
            first = float(entry.setdefault('first_failed', now))
            if tries >= MAX_TRIES and now - first >= GIVE_UP_AFTER:
                data['entries'].pop(entry_id, None)
                counts['gave_up'] += 1
                if entry.get('media') != 'resume':
                    unsent.append('could not be sent')
            else:
                entry['retry_at'] = now + RETRY_WAITS[min(tries - 1, len(RETRY_WAITS) - 1)]
        left = sum(1 for e in data['entries'].values() if e.get('service') == service)
        counts['left'] = left
        if not left:
            data['meta'].pop(service, None)
    _update(finish)
    if unsent:
        try:
            reset = getattr(sender, 'reset_local', None)
            if reset:
                reset(service)
                _log(f'{service}: local copy re-read ({", ".join(sorted(set(unsent)))})')
        except Exception as exc:
            _log(f'{service}: local copy not reset ({type(exc).__name__}: {exc})')
    _tell(service, counts)
    return counts


def _tell(service, counts):
    name = api_limit.NAMES[service]
    parts = []
    if counts['sent']:
        parts.append(f'{counts["sent"]} saved change{"s" if counts["sent"] != 1 else ""} sent')
    if counts['skipped']:
        parts.append(f'{counts["skipped"]} skipped (already there or not recognised)')
    if counts.get('gave_up'):
        parts.append(f'{counts["gave_up"]} dropped (could not be sent for more than a day)')
    if counts['expired']:
        parts.append(f'{counts["expired"]} dropped (older than 7 days)')
    if counts.get('changed'):
        parts.append(f'{counts["changed"]} not sent (changed on {name} since, or on another list there)')
    if counts['other_account']:
        parts.append(f'{counts["other_account"]} dropped (made under another {name} sign-in)')
    if parts:
        api_limit._notify(f'{api_limit.ADDON_NAME}: {name}', f'{name}: ' + ', '.join(parts) + '.')
        _log(f'{service}: ' + ', '.join(parts))
