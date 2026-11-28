# -*- coding: utf-8 -*-
"""Minimal HTTP client on top of urllib (no third-party dependency)."""
import json
import socket
import threading

from urllib.parse import urlencode

# 0.40.5~beta2 (user request: memory and speed): urllib.request (with ssl, http.client, email) is imported only
# for the first real request, not by every action of the subtitle window that needs no network.

from . import USER_AGENT


class NetworkError(Exception):
    """Connection problem (DNS, timeout, refused...)."""


# Set when the subtitle list has been given to Kodi (0.28.1): Kodi shows the list only once every Python
# thread of the script has ended (up to 30 s), so the work still running in the background (a slow
# source, the fingerprint, the tracks of the video, the folders) stops at its next step.
STOP = threading.Event()


class Stopped(NetworkError):
    """The work was abandoned: the list has already been shown."""


def check_stop():
    if STOP.is_set():
        raise Stopped("abandoned: the list is already shown")


def _cookies(headers):
    try:
        return list(headers.get_all("Set-Cookie") or [])
    except Exception:
        return []


class Response(object):
    def __init__(self, status, body, headers=None, cookies=None):
        self.status = status
        self.body = body
        self.headers = headers or {}
        self.cookies = cookies or []  # every Set-Cookie line (a dict of headers keeps only one)

    @property
    def text(self):
        return self.body.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.text)

    def header(self, name, default=None):
        for key, value in self.headers.items():
            if key.lower() == name.lower():
                return value
        return default


class HttpClient(object):
    """Send requests and return a Response whatever the HTTP status.

    Only network failures raise (NetworkError); engines decide what an HTTP
    error status means for them.
    """

    def __init__(self, timeout=30, user_agent=USER_AGENT):
        self.timeout = timeout
        self.user_agent = user_agent

    def request(self, method, url, params=None, form=None, json_body=None, headers=None, data=None):
        check_stop()
        if params:
            url = "%s%s%s" % (url, "&" if "?" in url else "?", urlencode(params, doseq=True))
        all_headers = {"User-Agent": self.user_agent, "Accept": "application/json"}
        if data is not None:
            pass  # raw body (bytes), e.g. a SOAP envelope
        elif form is not None:
            data = urlencode(form, doseq=True).encode("utf-8")
            all_headers["Content-Type"] = "application/x-www-form-urlencoded;charset=utf-8"
        elif json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            all_headers["Content-Type"] = "application/json"
        all_headers.update(headers or {})
        from urllib.error import HTTPError, URLError
        from urllib.request import Request, urlopen

        req = Request(url, data=data, headers=all_headers, method=method)
        try:
            resp = urlopen(req, timeout=self.timeout)
            return Response(resp.getcode(), resp.read(), dict(resp.headers.items()),
                            _cookies(resp.headers))
        except HTTPError as err:
            body = err.read() if hasattr(err, "read") else b""
            return Response(err.code, body, dict(err.headers.items()) if err.headers else {},
                            _cookies(err.headers))
        except (URLError, socket.timeout, socket.error) as err:
            raise NetworkError(str(getattr(err, "reason", err)))

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)
