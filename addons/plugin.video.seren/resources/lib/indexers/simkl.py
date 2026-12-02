import threading
import time
from functools import cached_property
from functools import wraps
from urllib import parse

import xbmc
import xbmcgui

from resources.lib.common import tools
from resources.lib.indexers.apibase import ApiBase
from resources.lib.modules.exceptions import LockTimeout, UnexpectedResponse
from resources.lib.modules import account_rows, api_limit
from resources.lib.modules.global_lock import GlobalLock
from resources.lib.modules.globals import g

# Simkl AUTH V2 (device sign-in) is the only login Seren uses (3.9.275 removed AUTH V1). The login lives in simkl.v2.*; the old V1 settings
# (simkl.auth / simkl.expires) are never read, and are blanked once a V2 login exists (V1_LEFTOVER). With no V2 login Seren is signed out.
V2_CLIENT_ID = "ee5af9c4fa0e137f909c1a5730c0e152a3e8a486287ca118cc873b2a405f33c7"  # the Seren app registered on simkl.com (device code type, no secret)
V2_SCOPE = "media:read media:write"
V2_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
V2_REFRESH_LEAD = 24 * 3600  # Simkl: renew when about a day is left (an access token lasts 7 days)
V2_SETTINGS = ["simkl.v2.auth", "simkl.v2.refresh", "simkl.v2.expires", "simkl.v2.scope"]
V1_LEFTOVER = ["simkl.auth", "simkl.expires"]  # the AUTH V1 token and its expiry: dead once V1 ends, never used by this build
V2_REFRESH_LOCK = "SimklRefresh"


def _log_connection_error(args, kwarg, e):
    g.log(f"Connection Error to Simkl: {args} - {kwarg}", "error")
    g.log(e, "error")


INT_SETTINGS = ("simkl.expires", "simkl.v2.expires")  # integer settings: Kodi ignores an empty string for them, so "cleared" is 0


def _blank(setting_id):
    if setting_id in INT_SETTINGS:
        g.set_setting(setting_id, "0")
    else:
        g.clear_setting(setting_id)


def _clear_v2_login():
    """Blank the login (V2 keys and any V1 leftover) and the account name / id that came with it."""
    for i in V2_SETTINGS + V1_LEFTOVER + ["simkl.username", "simkl.account_id"]:
        _blank(i)


def _drop_v1_leftover():
    """Blank the AUTH V1 token once a V2 login exists. Writes only when a V1 value is actually stored, so it costs nothing on later calls."""
    for i in V1_LEFTOVER:
        if g.get_setting(i) not in ("", "0", None):
            _blank(i)


def _error_code(response):
    """The `error` of a Simkl JSON error body, '' when there is none."""
    try:
        body = response.json()
    except Exception:  # pylint: disable=broad-except
        return ""
    return str(body.get("error") or "") if isinstance(body, dict) else ""


def simkl_guard_response(func):
    """
    Decorator for Simkl API requests, handles connection errors and auth resets
    :param func:
    :return:
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        method_class = args[0]
        method_class._load_settings()
        import requests

        try:
            method_class._renew_if_due()
            response = func(*args, **kwargs)
            if response.status_code in [200, 201, 204]:
                return response

            if response.status_code == 401:
                return method_class._handle_v2_401(func, response, args, kwargs)

            g.log(
                f"Simkl returned a {response.status_code} while requesting {response.url}",
                "error",
            )
            return response
        except requests.exceptions.ConnectionError as e:
            _log_connection_error(args, kwargs, e)
            raise
        except Exception as e:
            _log_connection_error(args, kwargs, e)
            raise

    return wrapper


class SimklAPI(ApiBase):
    """
    Class to handle interactions with the Simkl API
    """

    ApiUrl = "https://api.simkl.com/"

    username_setting_key = "simkl.username"

    def __init__(self):
        self.access_token = None
        self.refresh_token = None
        self.token_expires = 0
        self.username = None
        self.account_id = None
        self._load_settings()
        self.language = g.get_language_code()

    @cached_property
    def session(self):
        import requests
        from resources.lib.indexers import limit_session

        session = requests.Session()
        limit_session.mount(session, [429, 500, 502, 503, 504, 520, 521, 522, 524, 530])
        return session

    # region Auth
    def _get_headers(self):
        headers = {
            "Content-Type": "application/json",
            "User-Agent": g.USER_AGENT,
        }
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        return headers

    def _default_params(self):
        """
        client_id/app-name/app-version are required URL params on every Simkl endpoint
        (not headers - Simkl has no api-key header, unlike Trakt's trakt-api-key)
        """
        return {
            "client_id": self.client_id,
            "app-name": g.ADDON_NAME,
            "app-version": g.CLEAN_VERSION,
        }

    def revoke_auth(self):
        """
        Clears local Simkl authorisation. The login is also revoked on simkl.com (POST /oauth2/revoke, best effort).
        :return:
        """
        self._revoke_v2_on_server()
        _clear_v2_login()
        self.access_token = None
        self.refresh_token = None
        self.token_expires = 0
        self.username = None
        self.account_id = None
        xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(31072))

    def _revoke_v2_on_server(self):
        token = self.refresh_token or self.access_token
        if not token:
            return
        self._oauth_post("oauth2/revoke", {"client_id": V2_CLIENT_ID, "token": token})

    # region V2 tokens
    def _oauth_post(self, path, form):
        """
        POST a form to a Simkl /oauth2/ endpoint. These calls carry no Authorization header and never go through
        simkl_guard_response (a failed refresh must not start another refresh).
        :return: the response, or None when Simkl could not be reached
        """
        try:
            return self.session.post(
                parse.urljoin(self.ApiUrl, path),
                data=form,
                params={"app-name": g.ADDON_NAME, "app-version": g.CLEAN_VERSION},
                headers={"User-Agent": g.USER_AGENT, "Accept": "application/json"},
                timeout=15,
            )
        except Exception as e:  # pylint: disable=broad-except
            g.log(f"Simkl {path} not reached: {type(e).__name__}", "warning")
            return None

    def _save_v2_tokens(self, data):
        """Stores the answer of a V2 token request. Simkl does not rotate the refresh token (the answer repeats it), so a
        missing one keeps the stored value; the scope is checked because a mistyped scope silently gives read-only access."""
        access = data.get("access_token")
        if not access:
            return False
        g.set_setting("simkl.v2.auth", access)
        self.v2_token = self.access_token = access
        refresh = data.get("refresh_token")
        if refresh:
            g.set_setting("simkl.v2.refresh", refresh)
            self.refresh_token = refresh
        try:
            self.token_expires = time.time() + int(data.get("expires_in") or 0) if data.get("expires_in") else 0
        except (TypeError, ValueError):
            self.token_expires = 0
        g.set_setting("simkl.v2.expires", str(int(self.token_expires)))
        scope = data.get("scope")
        if scope:
            g.set_setting("simkl.v2.scope", str(scope))
            if "media:write" not in str(scope):
                g.log(f"Simkl V2 login has no media:write scope: {scope}", "warning")
        self.client_id = V2_CLIENT_ID
        return True

    def _expiring(self, lead=V2_REFRESH_LEAD):
        return bool(self.token_expires) and self.token_expires < time.time() + lead

    def _renew_if_due(self):
        """Renew the access token before it runs out (a day's lead), or get one when only the refresh token is stored."""
        if not self.refresh_token:
            return
        if self.access_token and not self._expiring():
            return
        self._refresh(seen_access=self.access_token)

    def _refresh(self, seen_access):
        """
        Trades the stored refresh token for a new access token. True when a usable access token is stored afterwards.
        Simkl kills the old access token the moment a new one is issued, so only one process may refresh at a time and the
        login is read again inside the lock: whoever comes second finds the new token and sends nothing.
        The login is cleared only when Simkl answers 400 invalid_grant (the refresh token is gone: revoked or unused for 180 days);
        a network failure, 429 or 5xx keeps it for the next try.
        """
        try:
            with GlobalLock(V2_REFRESH_LOCK, timeout=30):
                self._load_settings()
                if self.access_token and self.access_token != seen_access and not self._expiring():
                    g.log("Simkl login was renewed elsewhere - using the saved one")
                    return True
                if not self.refresh_token:
                    return False
                response = self._oauth_post(
                    "oauth2/token",
                    {"grant_type": "refresh_token", "client_id": V2_CLIENT_ID, "refresh_token": self.refresh_token},
                )
                if response is None:
                    return False
                if response.status_code == 200:
                    try:
                        data = response.json()
                    except ValueError:
                        data = {}
                    if self._save_v2_tokens(data):
                        g.log("Refreshed Simkl token")
                        return True
                    g.log("Simkl token refresh: no access token in the answer, login kept", "warning")
                    return False
                if response.status_code == 400 and _error_code(response) == "invalid_grant":
                    self._v2_signed_out("refresh token refused (invalid_grant)")
                    return False
                g.log(f"Simkl token refresh: HTTP {response.status_code}, login kept", "warning")
                return False
        except LockTimeout:
            g.log("Simkl token refresh: another refresh is still running, giving up for now", "warning")
            self._load_settings()
            return bool(self.access_token) and not self._expiring(0)

    def _v2_signed_out(self, reason):
        _clear_v2_login()
        self.access_token = self.refresh_token = None
        self.token_expires = 0
        self.username = self.account_id = None
        g.log(f"Simkl signed out locally: {reason}", "warning")
        if g.get_bool_setting("general.watchAccountNotifications", True) and not g.get_runtime_setting("simkl.signedout.notified"):
            g.set_runtime_setting("simkl.signedout.notified", "1")
            xbmcgui.Dialog().notification(g.ADDON_NAME, "Simkl: sign in again (the saved login was refused)")

    def _handle_v2_401(self, func, response, args, kwargs):
        """
        A 401 on a V2 request. Never clears the login by itself: invalid_client / user_token_required are configuration
        problems, and an expired or replaced access token is repaired by a refresh. At most one retry.
        """
        code = _error_code(response)
        if code in ("invalid_client", "user_token_required"):
            g.log(f"Simkl returned 401 {code} while requesting {response.url.split('?')[0]}", "error")
            return response
        used = self.access_token
        self._load_settings()
        renewed = bool(self.access_token) and self.access_token != used
        if not renewed:
            if not self._refresh(seen_access=used):
                return response
        retry = func(*args, **kwargs)
        if retry.status_code == 401:
            g.log("Simkl: still 401 after a refresh, login kept", "warning")
        return retry

    # endregion

    def auth(self):
        """
        Performs the Simkl AUTH V2 device sign-in (a code approved at simkl.com/pin)
        :return: None
        """
        self.username = None
        response = self._oauth_post("oauth2/device", {"client_id": V2_CLIENT_ID, "scope": V2_SCOPE})
        if response is None or not response.ok:
            xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(31079))
            return
        try:
            data = response.json()
            user_code = data["user_code"]
            device_code = data["device_code"]
            verification_uri = data.get("verification_uri") or data.get("verification_url") or "https://simkl.com/pin"
            interval = max(int(data.get("interval", 5)), 1)
            token_ttl = int(data.get("expires_in", 900))
        except (KeyError, ValueError, TypeError):
            xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(31080))
            raise

        tools.copy2clip(user_code)

        qr_link = data.get("verification_uri_complete") or f"{verification_uri.rstrip('/')}?user_code={user_code}"
        qr_image = tools.make_code_qr(qr_link, "simkl_qr.png")

        from resources.lib.gui.windows.qr_auth_window import QRAuthWindow

        window = QRAuthWindow("qr_auth_window.xml", g.ADDON_PATH)
        window.set_title(g.get_language_string(31074))
        window.set_qr_image(qr_image)
        window.set_details(
            g.get_language_string(31075).format(verification_uri),
            g.get_language_string(31076).format(user_code),
        )
        window_thread = threading.Thread(target=window.doModal)
        window_thread.start()

        done = False
        failed = False
        deadline = time.monotonic() + token_ttl
        next_poll = time.monotonic() + interval
        try:
            while not done and not failed and time.monotonic() < deadline and not window.canceled_by_user:
                xbmc.sleep(1000)
                if time.monotonic() >= next_poll:
                    outcome = self._auth_poll(device_code)
                    if outcome == "slow_down":
                        interval += 5  # Simkl: add 5 seconds, retrying sooner extends the lockout
                    done = outcome == "done"
                    failed = outcome == "stop"
                    next_poll = time.monotonic() + interval
                minutes, seconds = divmod(max(int(deadline - time.monotonic()), 0), 60)
                window.set_status(f"{minutes:02d}:{seconds:02d}")
        finally:
            window.close()
            window_thread.join(5)
            del window

        if done:
            xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(31078))
            if self.username:
                self._sync_simkl_user_data_if_required()

    def _auth_poll(self, device_code):
        """
        Polls the V2 device sign-in once. Simkl answers 400 with an error code while the user has not approved
        (there is no "denied" answer: a refused code simply stays pending until it expires).
        :return: "done" (login saved), "pending", "slow_down" or "stop" (expired / unusable: no point in polling on)
        """
        response = self._oauth_post(
            "oauth2/token",
            {"grant_type": V2_DEVICE_GRANT, "client_id": V2_CLIENT_ID, "device_code": device_code},
        )
        if response is None:
            return "pending"
        if response.status_code == 200:
            try:
                data = response.json()
            except ValueError:
                return "pending"
            if data.get("access_token"):
                return self._auth_success(data)
            return "pending"
        code = _error_code(response)
        if code == "slow_down":
            return "slow_down"
        if code == "expired_token":
            xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(31081))
            return "stop"
        if response.status_code == 401:
            g.log(f"Simkl device sign-in refused: {code or response.status_code}", "error")
            xbmcgui.Dialog().ok(g.ADDON_NAME, g.get_language_string(31079))
            return "stop"
        return "pending"

    def _auth_success(self, data):
        if not self._save_v2_tokens(data):
            return "pending"
        username = self.get_username()
        self.username = username
        g.set_setting(self.username_setting_key, username or "")
        return "done"

    def _sync_simkl_user_data_if_required(self):
        # Synchronise Simkl Database with new user (mirrors Trakt's
        # _sync_trakt_user_data_if_required)
        from resources.lib.database.simkl_sync import activities

        database = activities.SimklSyncDatabase()
        if database.activities["simkl_username"] != self.username:
            database.flush_activities()
            database.set_simkl_user(self.username)
            xbmc.executebuiltin(f'RunPlugin("{g.BASE_URL}?action=syncSimklActivities")')

    # endregion

    # region settings
    def _load_settings(self):
        self.client_secret = g.get_setting("simkl.secret", "")
        self.v2_token = g.get_setting("simkl.v2.auth")
        self.refresh_token = g.get_setting("simkl.v2.refresh")
        self.client_id = V2_CLIENT_ID
        self.access_token = self.v2_token
        self.token_expires = g.get_float_setting("simkl.v2.expires")
        if self.v2_token or self.refresh_token:
            _drop_v1_leftover()
        self.username = g.get_setting(self.username_setting_key)
        self.account_id = g.get_setting("simkl.account_id")

    # endregion

    @simkl_guard_response
    def get(self, url, **params):
        """
        Performs a GET request to specified endpoint and returns response
        :param url: endpoint to perform request against
        :param params: URL params for request
        :return: request response
        """
        timeout = params.pop("timeout", 10)
        params.update(self._default_params())
        return self.session.get(
            parse.urljoin(self.ApiUrl, url),
            params=params,
            headers=self._get_headers(),
            timeout=timeout,
        )

    def get_json(self, url, **params):
        """
        Performs a GET request to specified endpoint and returns JSON response
        :param url: endpoint to perform request against
        :param params: URL params for request
        :return: JSON response, or None on failure
        """
        try:
            response = self.get(url, **params)
        except Exception as e:
            g.log(f"Failed to contact Simkl: {e}", "error")
            return None
        if response is None or not response.ok:
            return None
        try:
            return response.json()
        except ValueError:
            return None

    def get_json_or_raise(self, url, **params):
        """
        Performs a GET request to specified endpoint and returns JSON response.
        Unlike get_json(), raises on a genuine failure (non-ok status,
        unparseable body) instead of returning None - so a legitimate `null`
        JSON body (Simkl's documented empty-result convention for some
        endpoints, e.g. sync/all-items/{type}/{status}) can be trusted by the
        caller as confirmed data, not mistaken for a failed request. A
        connection-level exception from self.get() is left to propagate as-is
        (already logged by simkl_guard_response).
        :param url: endpoint to perform request against
        :param params: URL params for request
        :return: JSON response, which may legitimately be None
        """
        response = self.get(url, **params)
        if response is None or not response.ok:
            raise UnexpectedResponse(response)
        try:
            return response.json()
        except ValueError as e:
            unreadable = e
        raise UnexpectedResponse(response) from unreadable  # raised outside the except: a bad reply is one line, not a code error report

    @simkl_guard_response
    def post(self, url, data=None, **params):
        """
        Performs a POST request to the specified endpoint and returns response
        :param url: URL endpoint to perform request to
        :param data: POST data to send to endpoint
        :param params: URL params for request
        :return: requests response
        """
        timeout = params.pop("timeout", 10)
        params.update(self._default_params())
        return self.session.post(
            parse.urljoin(self.ApiUrl, url),
            json=data,
            params=params,
            headers=self._get_headers(),
            timeout=timeout,
        )

    def post_json(self, url, data=None, **params):
        """
        Performs a POST request to specified endpoint and returns JSON response.
        Wraps self.post() in the same try/except get_json() uses, not MDBListAPI's
        post_json() shape - MDBListAPI.post() catches its own connection errors and
        returns None, but SimklAPI.post() is @simkl_guard_response-decorated like get()
        and can raise (the decorator only swallows nothing - it re-raises after logging).
        :param url: endpoint to perform request against
        :param data: POST data to send to endpoint
        :param params: URL params for request
        :return: JSON response, or None on failure
        """
        try:
            response = self.post(url, data, **params)
        except Exception as e:
            g.log(f"Failed to contact Simkl: {e}", "error")
            return None
        if response is None or not response.ok:
            return None
        try:
            return response.json()
        except ValueError:
            return None

    @simkl_guard_response
    def delete(self, url, **params):
        """
        Performs a DELETE request to the specified endpoint and returns response
        :param url: endpoint to perform request against
        :param params: URL params for request
        :return: request response
        """
        timeout = params.pop("timeout", 10)
        params.update(self._default_params())
        return self.session.delete(
            parse.urljoin(self.ApiUrl, url),
            params=params,
            headers=self._get_headers(),
            timeout=timeout,
        )

    def account_info_to_dialog(self):
        """
        Shows the signed-in Simkl account (username, account id/type, time zone, join date) in a select dialog.
        Mirrors Account Manager's Simkl Account Info. Reads only: unlike get_username() it does not cache the
        account id into settings.
        """
        title = f"{g.ADDON_NAME}: Simkl Account"
        saved_user = g.get_setting(self.username_setting_key)

        def _offline(reason):
            # the rows of the last read (same account only), else the saved username; then the Status row
            xbmcgui.Dialog().select(title, account_rows.offline_items("simkl", reason, account_rows.who(self.refresh_token or self.access_token), saved_user))

        try:
            if not (self.access_token or self.refresh_token):
                xbmcgui.Dialog().ok(g.ADDON_NAME, "Simkl: Not authorized - authorize from settings.")
                return
            response = self.post("users/settings")
            if response is None or response.status_code != 200:
                status = getattr(response, "status_code", None)
                g.log(f"Simkl account info unavailable: HTTP {status}", "warning")
                _offline(f"HTTP {status} from Simkl" if status else "no response from Simkl")
                return
            try:
                data = response.json()
            except ValueError:
                data = None
            if not isinstance(data, dict):
                _offline("unreadable response from Simkl")
                return
            user = data.get("user") or {}
            account = data.get("account") or {}
            items = [f"Username:  {user.get('name') or saved_user or 'N/A'}"]
            if account.get("id"):
                items.append(f"Account ID:  {account['id']}")
            if account.get("type"):
                items.append(f"Account type:  {str(account['type']).capitalize()}")
            if account.get("timezone"):
                items.append(f"Timezone:  {account['timezone']}")
            if user.get("joined_at"):
                items.append(f"Joined:  {str(user['joined_at'])[:19].replace('T', ' ').replace('Z', '')}")
            items.append("Status:  Online")
            account_rows.remember("simkl", items, account_rows.who(self.refresh_token or self.access_token))
            xbmcgui.Dialog().select(title, items)
        except Exception as e:
            g.log(f"Simkl account_info_to_dialog error: {type(e).__name__}: {e}", "error")
            _offline("Simkl unreachable")

    def get_username(self):
        """
        Fetch current signed in user's username, caching numeric account id as a side effect
        :return: string username or None
        """
        response = self.post("users/settings")
        if not response.ok:
            return None
        data = response.json()
        self.account_id = data.get("account", {}).get("id")
        if self.account_id:
            g.set_setting("simkl.account_id", str(self.account_id))
        return data.get("user", {}).get("name")
