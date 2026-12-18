# -*- coding: utf-8 -*-
"""OpenSubtitles.com REST API (not the old opensubtitles.org, which blocks add-ons).

Works without any setting thanks to the keys of ``appkeys`` (each sent with the User-Agent of its
application). OpenSubtitles' rules
(Getting started, Terms of use for integrators, 2026-10-13): one key per application, users
must not be asked for their own key (0.35.0: the setting is gone); without an account, 5
downloads per IP and per 24 hours; a free account gives 20 a day, VIP 1000. The user token
(JWT) is valid 24 hours: it is kept, and the login (rate limited, "expensive") only made when
it expires or is refused. The remaining downloads and the reset time of each answer are
kept, so that the user is warned before the limit and told when it comes back.
"""
import base64
import calendar
import hashlib
import json
import os
import time

from .. import USER_AGENT, appkeys
from .base import (
    Provider,
    ProviderAccountRequired,
    ProviderAuthError,
    ProviderError,
    ProviderQuotaError,
    SubtitleResult,
    check_server,
)

BASE_URL = "https://api.opensubtitles.com/api/v1"
STATE_FILE = "opensubtitles.json"  # in the profile folder: token and quota (never the password)
TOKEN_MARGIN = 300  # seconds: a token about to expire is renewed
ANONYMOUS_DOWNLOADS = 5  # per IP and per 24 hours without an account


def _token_expiry(token, now):
    """Expiry time written in the JWT ("exp" claim), else 23 hours from now."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8"))["exp"])
    except Exception:
        return now + 23 * 3600


def _utc_seconds(text):
    """"2022-01-30T06:00:53.000Z" -> seconds since the epoch, else None."""
    try:
        return float(calendar.timegm(time.strptime(str(text)[:19], "%Y-%m-%dT%H:%M:%S")))
    except (TypeError, ValueError):
        return None


def _code(lang):
    return lang.lower()  # "en", "pt-br", "zh-cn"...


class OpenSubtitlesProvider(Provider):
    id = "opensubtitles"
    name = "OpenSubtitles"
    requires_key = True
    color = "FF4FC3F7"

    @property
    def api_key(self):
        """The key of the SubTranslate application (users never give their own: OpenSubtitles' rule)."""
        return appkeys.OPENSUBTITLES

    @property
    def uses_app_key(self):
        return bool(appkeys.OPENSUBTITLES)

    @property
    def username(self):
        return (self.config.get("username") or "").strip()

    # -- remembered state: token and download quota ---------------------------------------
    def _state_path(self):
        folder = self.config.get("state_dir")
        return os.path.join(folder, STATE_FILE) if folder else None

    def _load_state(self):
        path = self._state_path()
        if not path:
            return getattr(self, "_memory_state", {})
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_state(self, data):
        path = self._state_path()
        if not path:
            self._memory_state = data
            return
        try:
            if not os.path.isdir(os.path.dirname(path)):
                os.makedirs(os.path.dirname(path))
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(data, handle)
        except OSError:
            pass

    def _account(self):
        """Who the state belongs to: a digest of the application key and the username, never either of them.
        The quota and the token of another key (a new key in a new version, 0.35.0~beta5) are not used."""
        name = self.username.lower()
        return hashlib.sha1(("%s\n%s" % (self.api_key, name)).encode("utf-8")).hexdigest()[:12]

    def quota(self, now=None):
        """``{"remaining", "reset", "account"}`` of the last download answer, or {} when unknown or past
        its reset time."""
        state = self._load_state().get("quota") or {}
        if not state or state.get("account") != self._account():
            return {}
        if state.get("reset") and (now or time.time()) >= state["reset"]:
            return {}
        return state

    @property
    def account_offered(self):
        """The free account was suggested once already (user decision: only once, 0.35.0)."""
        return bool(self._load_state().get("account_offered"))

    def mark_account_offered(self):
        state = self._load_state()
        state["account_offered"] = True
        self._save_state(state)

    def exhausted(self, now=None):
        quota = self.quota(now)
        return bool(quota) and quota.get("remaining", 1) <= 0

    # -- key pool: the application key first, then the fallback keys (appkeys.OPENSUBTITLES_FALLBACK) --
    def _pool(self):
        """``[(key id, user agent, api key), ...]``; the id is a digest, the keys are never written to disk."""
        pool = []
        if self.api_key:
            pool.append(("0", appkeys.OPENSUBTITLES_AGENT, self.api_key))
        seen = {self.api_key}
        for agent, key in getattr(appkeys, "OPENSUBTITLES_FALLBACK", []):
            if key and key not in seen:
                seen.add(key)
                pool.append((hashlib.sha1(key.encode("utf-8")).hexdigest()[:8], agent, key))
        return pool

    def _spent(self, now=None):
        """``{key id: reset time}`` of the keys whose downloads of the day are used (reset time not passed)."""
        now = now or time.time()
        state = self._load_state().get("spent") or {}
        if state.get("account") != self._account():
            return {}
        return {k: v for k, v in (state.get("keys") or {}).items() if v and v > now}

    def _mark_spent(self, key_id, reset=None, now=None):
        now = now or time.time()
        state = self._load_state()
        keys = self._spent(now)
        keys[key_id] = reset if reset and reset > now else now + 3600  # reset time unknown: ask again in 1 hour
        state["spent"] = {"account": self._account(), "keys": keys}
        self._save_state(state)

    def _note_quota(self, data, key_id="0"):
        """Keeps the last answer. The quota shown (and the demotion of OpenSubtitles) is that of the key in
        use, and reaches 0 only when every key of the pool is used."""
        remaining = data.get("remaining")
        if remaining is None:
            return
        remaining = int(remaining)
        reset = _utc_seconds(data.get("reset_time_utc"))
        if remaining <= 0:
            self._mark_spent(key_id, reset)
        state = self._load_state()
        pool_ids = [entry[0] for entry in self._pool()]
        spent = self._spent()
        if remaining <= 0 and all(i in spent for i in pool_ids):
            reset = min(spent.values()) if spent else reset
            state["quota"] = {"remaining": 0, "reset": reset, "account": self._account()}
        elif remaining <= 0:
            state.pop("quota", None)  # another key still has downloads: nothing to warn about
        else:
            state["quota"] = {"remaining": remaining, "reset": reset, "account": self._account()}
        self._save_state(state)

    @property
    def configured(self):
        return bool(self.api_key)

    def _headers(self, token=None, entry=None):
        if entry:
            _, agent, key = entry
        else:
            key, agent = self.api_key, appkeys.OPENSUBTITLES_AGENT
        if not key:
            raise ProviderAuthError("OpenSubtitles: no API key configured")
        headers = {"Api-Key": key, "User-Agent": agent, "Accept": "application/json"}
        if token:
            headers["Authorization"] = "Bearer %s" % token
        return headers

    def _check(self, resp):
        check_server(resp, "OpenSubtitles")
        if resp.status in (401, 403):
            raise ProviderAuthError("OpenSubtitles: invalid API key or account")
        if resp.status == 406 or (resp.status == 429 and "download" in resp.text.lower()):
            raise ProviderQuotaError("OpenSubtitles: daily download quota exhausted")
        if resp.status != 200:
            raise ProviderError("OpenSubtitles: HTTP %d" % resp.status)

    def _query(self, params):
        resp = self.http.get(BASE_URL + "/subtitles", params=params, headers=self._headers())
        self._check(resp)
        results = []
        for item in resp.json().get("data", []):
            attrs = item.get("attributes", {})
            files = attrs.get("files") or []
            if not files:
                continue
            result = SubtitleResult(
                self.id, files[0].get("file_id"), attrs.get("language"),
                attrs.get("release") or files[0].get("file_name"),
                attrs.get("hearing_impaired"), attrs.get("download_count"), files[0].get("file_name"),
            )
            result.sync = result.hash_match = bool(attrs.get("moviehash_match"))  # 0.39.2~beta8: this very file
            results.append(result)
        return results

    def search(self, media, langs):
        params = {"languages": ",".join(sorted(_code(l) for l in langs))}
        # 0.39.2~beta8 (user request): the fingerprint of the file is sent too: the subtitles made for this very
        # file come back marked ("moviehash_match"), the only reliable sync. Computed in this source's thread.
        if not getattr(media, "filehash", None) and getattr(media, "fingerprint_loader", None):
            try:
                fingerprint = media.fingerprint_loader()
            except Exception:
                fingerprint = None
            if fingerprint and fingerprint[0]:
                media.filehash, media.filesize = fingerprint
        if getattr(media, "filehash", None):
            params["moviehash"] = media.filehash
        if media.is_episode:
            params.update({"season_number": media.season, "episode_number": media.episode})
        attempts = []
        if media.imdb:
            number = int(media.imdb[2:])
            if media.is_episode:
                attempts.append(dict(params, parent_imdb_id=number))
            attempts.append(dict(params, imdb_id=number))
        elif media.tmdb.isdigit() and not media.is_episode:  # 2026-12-06: no IMDb id: the TMDb one of a movie
            attempts.append(dict(params, tmdb_id=int(media.tmdb)))
        query = media.show if media.is_episode else media.title
        if query:
            extra = {"query": query}
            if media.year and not media.is_episode:
                extra["year"] = media.year
            attempts.append(dict(params, **extra))
        for attempt in attempts:
            results = self._query(attempt)
            if results:
                return results
        return []

    def _login(self, force=False, now=None):
        """``(token, host)`` of the account (kept for its 24 hours), or ``(None, None)`` without one."""
        if not self.username:
            return None, None
        now = now or time.time()
        state = self._load_state()
        saved = state.get("token") or {}
        if not force and saved.get("account") == self._account() and saved.get("expires", 0) - TOKEN_MARGIN > now:
            return saved.get("value"), saved.get("host")
        resp = self.http.post(BASE_URL + "/login", headers=self._headers(),
                              json_body={"username": self.username, "password": self.config.get("password") or ""})
        if resp.status in (400, 401):
            raise ProviderAuthError("OpenSubtitles: wrong username or password")
        self._check(resp)
        data = resp.json()
        token = data.get("token")
        host = data.get("base_url") or None  # "vip-api.opensubtitles.com" for VIP members
        user = data.get("user") or {}
        state["token"] = {"value": token, "host": host, "account": self._account(),
                          "expires": _token_expiry(token, now), "level": user.get("level"),
                          "allowed": user.get("allowed_downloads")}
        self._save_state(state)
        return token, host

    def user_info(self):
        """Account only (OpenSubtitles asks for a login): ``(level, remaining, allowed)`` from /infos/user, the
        remaining downloads kept like those of a download answer (0.35.0)."""
        token, host = self._login()
        if not token:
            return None
        url = ("https://%s/api/v1" % host if host else BASE_URL) + "/infos/user"
        resp = self.http.get(url, headers=self._headers(token))
        self._check(resp)
        data = resp.json().get("data") or {}
        remaining = data.get("remaining_downloads")
        if remaining is not None:
            state = self._load_state()
            old = state.get("quota") or {}
            reset = old.get("reset") if old.get("account") == self._account() else None
            state["quota"] = {"remaining": int(remaining), "reset": reset, "account": self._account()}
            self._save_state(state)
        return data.get("level"), remaining, data.get("allowed_downloads")

    def account_info(self):
        """``(level, downloads a day)`` of the account after a login, else None."""
        saved = self._load_state().get("token") or {}
        if saved.get("account") != self._account() or not self.username:
            return None
        return saved.get("level"), saved.get("allowed")

    def download(self, result, media=None):
        """Downloads with the first key of the pool that still has downloads; when a key reaches its daily
        limit (406, or 429 about downloads) the next one is used. The keys known to be used up are tried last."""
        token, host = self._login()
        pool = self._pool()
        if not pool:
            raise ProviderAuthError("OpenSubtitles: no API key configured")
        spent = self._spent()
        pool = [e for e in pool if e[0] not in spent] + [e for e in pool if e[0] in spent]
        body = {"file_id": int(result.ref)}
        relogged = False
        last_error = None
        resp = None
        for entry in pool:
            while True:
                url = ("https://%s/api/v1" % host if host else BASE_URL) + "/download"
                resp = self.http.post(url, headers=self._headers(token, entry), json_body=body)
                if token and not relogged and resp.status in (401, 406) and "token" in resp.text.lower():
                    token, host = self._login(force=True)  # expired or refused: one new login
                    relogged = True
                    continue
                break
            if resp.status == 401 and not token and "token" in resp.text.lower():
                # Searching works without an account, downloading may not (anonymous downloads switched off).
                raise ProviderAccountRequired("OpenSubtitles: a free account is needed to download")
            if resp.status == 406 or (resp.status == 429 and "download" in resp.text.lower()):
                try:
                    data = resp.json()
                except ValueError:
                    data = {}
                self._note_quota(dict(data, remaining=0), entry[0])
                last_error = ProviderQuotaError("OpenSubtitles: %s" % data.get("message", "daily download quota exhausted"))
                continue  # next key
            if resp.status in (401, 403, 429):  # key refused or rate limited: next key
                last_error = ProviderAuthError("OpenSubtitles: invalid API key or account")                     if resp.status != 429 else ProviderError("OpenSubtitles: HTTP 429")
                continue
            self._check(resp)
            key_id = entry[0]
            break
        else:
            if last_error:
                raise last_error
            raise ProviderQuotaError("OpenSubtitles: daily download quota exhausted")
        data = resp.json()
        self._note_quota(data, key_id)
        link = data.get("link")
        if not link:
            raise ProviderQuotaError("OpenSubtitles: %s" % data.get("message", "no download link"))
        file_resp = self.http.get(link, headers={"Accept": "*/*", "User-Agent": USER_AGENT})
        if file_resp.status != 200:
            raise ProviderError("OpenSubtitles: download failed (HTTP %d)" % file_resp.status)
        return file_resp.body
