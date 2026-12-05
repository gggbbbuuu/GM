"""Request limits of Trakt, MDBList, Simkl and WeTrakr: one shared pause per service and one notice.

When a service refuses requests for a while (HTTP 429), nothing more is sent to it until the time it gave, one notice says when
it should work again, and one more says when it does. Nothing here changes watch data: a paused request answers with the
same failure a real refusal gives.

State is one small file per service in addon_data (so it survives a Kodi restart and two services never overwrite each
other's file), mirrored into a Home window property that every Kodi interpreter reads.

The same file is used by TMDb Helper and Seren; only the five values below differ.
"""
import json
import os
import time
from urllib.parse import urlsplit

ADDON_ID = 'plugin.video.seren'
ADDON_NAME = 'Seren'
PROPERTY_PREFIX = 'Seren.ApiLimit.'
LOG_PREFIX = '[plugin.video.seren] ApiLimit: '
QUEUE_SETTING = 'limitqueue.enabled'

HOSTS = {'api.trakt.tv': 'trakt', 'auth.trakt.tv': 'trakt', 'apiz.trakt.tv': 'trakt', 'api.mdblist.com': 'mdblist', 'mdblist.com': 'mdblist',
         'api.simkl.com': 'simkl', 'api.wetrakr.com': 'wetrakr'}
NAMES = {'trakt': 'Trakt', 'mdblist': 'MDBList', 'simkl': 'Simkl', 'wetrakr': 'WeTrakr'}

SHORT_WAIT = 15            # a wait up to this long is left to the add-on's own handling (no shared pause, no notice)
NOTICE_CAP = 3             # at most this many limit pop-ups per service in one limit period (user, 2026-12-03)
LOCK_STALE = 20            # a notice lock file older than this belongs to a dead process
NOTICE_WAIT = 600          # a pause at least this long is announced
FIRST_BACKOFF = 60         # no wait given: 60 s, doubling ...
MAX_BACKOFF = 900          # ... up to 15 minutes
MAX_PAUSE = 86400          # the longest limit of any of the four services is a day
SAME_PAUSE = 3600          # a refusal within this long after a pause ran out still belongs to it; a later one is a new pause
WARN_SHARE = 0.10          # early warning when this share of a daily allowance is left
PROBE_SECONDS = 900        # after the reset time, how often the service loop may try one request to see whether it is back
NOTICE_MS = 12000

# Never held back, and an answer to one does not show that a limit has reset. MDBList answers its two with the daily limit
# used up (live, 2026-11-29); Simkl's documentation says title and episode lookups and redirects do not count (not probed).
# An entry ending in '/' is a prefix.
UNCOUNTED = {'mdblist': ('/user', '/sync/last_activities'), 'simkl': ('/movies/', '/tv/', '/anime/', '/redirect', '/redirect/')}
# Sign-in and token requests are never held back. The first step of a new sign-in also lifts the pause (it may be another account).
SIGN_IN_START = ('/oauth/device/code', '/oauth/device-authorization', '/oauth/pin')
PAUSE_KEYS = ('blocked_until', 'kind', 'notified', 'restore_pending', 'backoff', 'probed_at', 'pause_id')
DAILY_CODES = ('user_limit_exceeded', 'app_limit_exceeded', 'daily api limit exceeded', 'quota_exceeded', 'quota exceeded')


def _log(message):
    try:
        import xbmc
        xbmc.log(LOG_PREFIX + message, xbmc.LOGINFO)
    except Exception:
        pass


def _folder():
    import xbmcvfs
    return xbmcvfs.translatePath(f'special://profile/addon_data/{ADDON_ID}/')


def _window():
    import xbmcgui
    return xbmcgui.Window(10000)


def _icon():
    """The icon addon.xml declares (the two add-ons keep theirs in different places); '' = Kodi's own."""
    try:
        import xbmcaddon
        return xbmcaddon.Addon(ADDON_ID).getAddonInfo('icon')
    except Exception:
        return ''


def _notify(heading, message, service=None, until=0, opens=True):
    """Shows a pop-up; with a service it is a limit pop-up and counts against NOTICE_CAP. Returns True when shown."""
    try:
        if service and not _claim_notice(service, until, opens):
            return False
    except Exception as exc:
        _log(f'notice count not read ({type(exc).__name__}); shown')
    try:
        import xbmcgui
        xbmcgui.Dialog().notification(heading, message, _icon(), NOTICE_MS)
        return True
    except Exception as exc:
        _log(f'notice not shown ({type(exc).__name__})')
        return False


def _notices_path(service):
    return os.path.join(_folder(), f'api_limit_{service}_notices.json')


def _claim_notice(service, until=0, opens=True):
    """True when one more limit pop-up of this service may be shown. A period starts with the first counted pop-up and lasts until the
    reset it names (a day when none is known; a later reset extends it). opens=False ("working again"): shown uncounted when no period
    is open. One lock file, so every Kodi process shares the count."""
    path = _notices_path(service)
    lock = path + '.lock'
    os.makedirs(os.path.dirname(path), exist_ok=True)
    handle = None
    for _ in range(30):
        try:
            handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock) > LOCK_STALE:
                    os.remove(lock)
                    continue
            except OSError:
                pass
        except PermissionError:          # Windows: the owner is deleting it right now
            pass
        time.sleep(0.05)
    if handle is None:
        _log(f'{service}: limit notice not shown (count locked)')
        return False
    try:
        now = time.time()
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                rec = json.load(fh)
        except (OSError, ValueError):
            rec = {}
        rec = rec if isinstance(rec, dict) else {}
        end, count = float(rec.get('until') or 0), int(rec.get('count') or 0)
        if not 0 < end - now <= MAX_PAUSE + 60:
            end, count = 0, 0
        if not end and not opens:
            return True
        if count >= NOTICE_CAP:
            _log(f'{service}: limit notice suppressed ({NOTICE_CAP} shown until {clock(end)})')
            return False
        target = until if until and 0 < until - now <= MAX_PAUSE + 60 else now + MAX_PAUSE
        temp = f'{path}.{os.getpid()}.tmp'
        with open(temp, 'w', encoding='utf-8') as fh:
            json.dump({'until': max(end, target), 'count': count + 1}, fh)
        os.replace(temp, path)
        _log(f'{service}: limit notice {count + 1}/{NOTICE_CAP}')
        return True
    finally:
        os.close(handle)
        try:
            os.remove(lock)
        except OSError:
            pass


def _path(service):
    return os.path.join(_folder(), f'api_limit_{service}.json')


def load(service):
    try:
        raw = _window().getProperty(PROPERTY_PREFIX + service)
        if raw:
            return json.loads(raw)
    except Exception:
        pass
    state = {}
    try:
        with open(_path(service), 'r', encoding='utf-8') as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        state = {}
    state = state if isinstance(state, dict) else {}
    _mirror(service, state)
    return state


def _mirror(service, state):
    try:
        _window().setProperty(PROPERTY_PREFIX + service, json.dumps(state))
    except Exception:
        pass


def save(service, state):
    _mirror(service, state)
    path = _path(service)
    temp = f'{path}.{os.getpid()}.{int(time.time() * 1000)}.tmp'
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(temp, 'w', encoding='utf-8') as handle:
            json.dump(state, handle)
        os.replace(temp, path)
    except OSError as exc:
        _log(f'state of {service} not saved ({type(exc).__name__})')
        try:
            os.remove(temp)
        except OSError:
            pass


def service_for(url):
    try:
        return HOSTS.get((urlsplit(url).hostname or '').lower())
    except (ValueError, AttributeError, TypeError):
        return None


def _route(url):
    try:
        return '/' + urlsplit(url).path.strip('/')
    except (ValueError, AttributeError, TypeError):
        return '/'


def is_sign_in(url):
    return '/oauth' in _route(url)


def is_uncounted(service, url):
    route = _route(url)
    return any(route.startswith(r) if r.endswith('/') else route == r for r in UNCOUNTED.get(service, ()))


def blocked_until(service):
    """Epoch seconds until which nothing should be sent to the service, 0 when requests may be sent."""
    try:
        until = float(load(service).get('blocked_until') or 0)
    except (TypeError, ValueError):
        return 0
    return until if 0 < until - time.time() <= MAX_PAUSE + 60 else 0     # further off than a day: a clock that moved


def holds(url):
    """Seconds still to wait when a request to this address must not be sent now, else 0."""
    service = service_for(url)
    if not service or is_sign_in(url) or is_uncounted(service, url):
        return 0
    until = blocked_until(service)
    return max(1, int(until - time.time())) if until else 0


def clock(epoch):
    stamp = time.localtime(epoch + 59)      # to the next whole minute: a reset at midnight UTC must not read one minute early
    text = time.strftime('%I:%M %p', stamp).lstrip('0')
    return text if stamp.tm_yday == time.localtime().tm_yday else f'{text} tomorrow'


def paused_text(service):
    """For the account windows: '' while requests may be sent."""
    until = blocked_until(service)
    if not until:
        return ''
    reason = 'daily limit reached' if load(service).get('kind') == 'daily' else 'too many requests'
    return f'Paused until {clock(until)} ({reason})'


def paused_note():
    """' (Simkl paused until 3:00 AM tomorrow)' while a watch service is held back, '' otherwise. For a list that came up empty: it may only be
    a list that could not be read, and "nothing here" alone would say it has nothing in it. Names every paused service."""
    paused = [f'{NAMES[s]} paused until {clock(blocked_until(s))}' for s in NAMES if blocked_until(s)]
    return f' ({"; ".join(paused)})' if paused else ''


def clear(service):
    if load(service):
        save(service, {})
    try:  # a new sign-in may be another account: count its pop-ups from the start
        os.remove(_notices_path(service))
    except OSError:
        pass


def _header(headers, name):
    try:
        value = headers.get(name)
        if value is None:
            value = headers.get(name.lower())
        return value
    except AttributeError:
        return None


def _number(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _quotas(service, headers):
    """[(whose limit, limit, remaining, seconds until reset or None)] from the daily allowance headers of a reply."""
    found = []
    if service == 'mdblist':
        reset = _number(_header(headers, 'X-RateLimit-Reset'))
        found.append(('', _number(_header(headers, 'X-RateLimit-Limit')), _number(_header(headers, 'X-RateLimit-Remaining')),
                      int(reset - time.time()) if reset else None))
    elif service == 'wetrakr':
        reset = _number(_header(headers, 'X-Quota-Reset'))
        for prefix, whose in (('X-App-Quota', 'shared app limit'), ('X-App-User-Quota', 'your limit for this app'),
                              ('X-Quota', 'your account limit')):
            found.append((whose, _number(_header(headers, prefix + '-Limit')), _number(_header(headers, prefix + '-Remaining')), reset))
    return [q for q in found if q[1] and q[2] is not None]


def read_refusal(service, headers, body):
    """What an HTTP 429 says: (seconds to wait or None, True for a daily limit, whose limit)."""
    wait = _number(_header(headers, 'Retry-After'))
    if wait is not None and wait <= 0:
        wait = None
    text = (body or '')[:2000].lower()
    daily = any(code in text for code in DAILY_CODES)
    whose = ''
    for name, _limit, remaining, reset in _quotas(service, headers):
        if remaining <= 0:
            whose = name
            if service == 'wetrakr':
                daily = True
            if wait is None and reset and reset > 0:
                wait = reset
            break
    if service == 'wetrakr' and 'app_quota' in text:
        whose = 'shared app limit'
    if wait is not None and wait >= NOTICE_WAIT and service != 'trakt':
        daily = True        # Trakt has no daily limit: a long wait there is only a long wait
    if wait is not None:
        wait = min(wait, MAX_PAUSE)
    return wait, daily, whose


def refused(service, headers, body, keep_short=False):
    """Record an HTTP 429. keep_short=True pauses even for a few seconds (WeTrakr counts refused requests too).
    Returns the seconds the shared pause lasts, 0 when none was set."""
    wait, daily, whose = read_refusal(service, headers, body)
    state = load(service)
    ended = float(state.get('blocked_until') or 0)
    if state.get('notified') and ended and time.time() - ended > SAME_PAUSE:
        for key in PAUSE_KEYS:   # the service was never seen to answer again, but that pause is long over: say it anew
            state.pop(key, None)
        save(service, state)
    if wait is None:
        if not blocked_until(service):
            state['backoff'] = min(int(state.get('backoff') or 0) + 1, 8)
        wait = min(FIRST_BACKOFF * (2 ** (int(state.get('backoff') or 1) - 1)), MAX_BACKOFF)
    elif wait <= SHORT_WAIT and not daily and not keep_short:
        return 0
    until = time.time() + wait
    if until < float(state.get('blocked_until') or 0):
        until = float(state['blocked_until'])
    state['blocked_until'] = until
    if daily or state.get('kind') != 'daily':
        state['kind'] = 'daily' if daily else 'wait'
    announce = (daily or wait >= NOTICE_WAIT) and not state.get('notified')
    if announce:
        state['notified'] = True
        state['restore_pending'] = True
        state['probed_at'] = 0
        state['pause_id'] = int(time.time())     # names this pause (outbox.py shows its notices once per pause)
    save(service, state)
    _log(f'{service} refused a request (429): nothing sent for {int(until - time.time())} s'
         f'{" - daily limit" if daily else ""}{f" ({whose})" if whose else ""}')
    if announce:
        name = NAMES[service]
        if daily:
            limit = f'{name} daily limit reached' if not whose else f'{name}: {whose} used up'
            _notify(f'{ADDON_NAME}: {name}', f'{limit}. Resets about {clock(until)}.', service=service, until=until)
        else:
            _notify(f'{ADDON_NAME}: {name}', f'{name} paused until {clock(until)} (too many requests).', service=service, until=until)
    return int(until - time.time())


def accepted(service, url, headers):
    """Record a successful reply: lift an announced pause once it is really over, and warn before a daily limit runs out."""
    state = load(service)
    quotas = _quotas(service, headers)
    counted = not is_uncounted(service, url) and not is_sign_in(url)
    left = bool(quotas) and all(q[2] > 0 for q in quotas)
    over = time.time() >= float(state.get('blocked_until') or 0)
    changed = False
    if state.get('restore_pending') and over and (counted or left):
        for key in PAUSE_KEYS:
            state.pop(key, None)
        save(service, state)
        _log(f'{service} is answering again')
        _notify(f'{ADDON_NAME}: {NAMES[service]}', f'{NAMES[service]} is working again.', service=service, opens=False)
    elif counted and over and state.get('backoff'):
        state.pop('backoff', None)
        changed = True
    for whose, limit, remaining, reset in sorted(quotas, key=lambda q: q[2] / q[1]):
        if remaining <= 0 or remaining > limit * WARN_SHARE:      # at 0 the refusal gives the one notice
            continue
        window = int((time.time() + reset) // 3600) if reset and reset > 0 else int(time.time() // 86400)
        if abs(window - int(state.get('warned') or 0)) <= 1 or state.get('notified'):
            break
        state['warned'] = window
        changed = True
        when = f' Resets about {clock(time.time() + reset)}.' if reset and reset > 0 else ''
        label = f' ({whose})' if whose else ''
        _notify(f'{ADDON_NAME}: {NAMES[service]}',
                f'{NAMES[service]}: {remaining:,} of {limit:,} requests left today{label}.{when}',
                service=service, until=(time.time() + reset) if reset and reset > 0 else 0)
        break
    if changed:
        save(service, state)


def observe(url, response, keep_short=False):
    """Look at a real reply (not one made by paused_response). Never raises."""
    try:
        service = service_for(url)
        if not service or response is None:
            return
        status = response.status_code
        if status == 429:
            if not is_sign_in(url):          # sign-in polls use 429 to mean "ask less often"
                refused(service, response.headers, response.text, keep_short=keep_short)
        elif 200 <= status < 300:
            if is_sign_in(url):
                if _route(url) in SIGN_IN_START:
                    clear(service)
            else:
                accepted(service, url, response.headers)
    except Exception as exc:
        _log(f'reply not read ({type(exc).__name__}: {exc})')


def paused_response(url, seconds):
    """The reply a paused request gets: the same HTTP 429 the service itself would send."""
    import requests
    response = requests.models.Response()
    response.status_code = 429
    response.reason = 'Too Many Requests (paused by the add-on)'
    response.url = url
    response.encoding = 'utf-8'
    response._content = b'{"error": "paused until the request limit resets"}'
    response.headers['Retry-After'] = str(int(seconds))
    return response


def probes_due():
    """Services whose announced pause has run out and that nothing has confirmed as working yet. Each is returned at most
    once per PROBE_SECONDS; the background service then sends one counted request to it."""
    due = []
    now = time.time()
    for service in NAMES:
        state = load(service)
        if not state.get('restore_pending') or now < float(state.get('blocked_until') or 0):
            continue
        if 0 <= now - float(state.get('probed_at') or 0) < PROBE_SECONDS:
            continue
        state['probed_at'] = now
        save(service, state)
        due.append(service)
    return due
