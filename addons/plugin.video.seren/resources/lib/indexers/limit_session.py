"""
The HTTP adapter of the Trakt, MDBList and Simkl sessions: request limits (modules/api_limit.py).

Callers see what they saw before on a refused request: a GET / PUT / DELETE ends in requests' RetryError (here its subclass
LimitPaused), a POST returns the HTTP 429 reply. What changed: a long or daily wait is no longer slept through or retried
(urllib3 slept the whole Retry-After before each of four retries, hours for a daily limit), and while it lasts nothing is sent.
"""
import json
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3 import Retry

from resources.lib.modules import api_limit, outbox
from resources.lib.modules.globals import g

ATTEMPTS = 5  # the first try and four retries, as before
RETRYABLE = ("GET", "HEAD", "PUT", "DELETE", "OPTIONS", "TRACE")  # urllib3's own list: a POST is never sent twice


class LimitPaused(requests.exceptions.RetryError):
    """A request limit: refused by the service, or held back while its pause lasts."""


class _ServerErrorRetry(Retry):
    """urllib3's retries for server errors only. urllib3 also retries a 429 that carries Retry-After even when 429 is not in
    status_forcelist, so 429 has to be taken out of this set; the adapter below handles it."""

    RETRY_AFTER_STATUS_CODES = frozenset([413, 503])
    max_retry_after = None

    def get_retry_after(self, response):
        retry_after = super().get_retry_after(response)
        if retry_after is None or self.max_retry_after is None:
            return retry_after
        return min(retry_after, self.max_retry_after)


class LimitAdapter(HTTPAdapter):
    def send(self, request, **kwargs):
        wait = api_limit.holds(request.url)
        if wait:
            reply = api_limit.paused_response(request.url, wait)
            reply.request = request
            self._save(request)
            return self._refused(request, reply)
        service = api_limit.service_for(request.url)
        response = None
        for attempt in range(ATTEMPTS):
            response = super().send(request, **kwargs)
            if response.status_code != 429:
                api_limit.observe(request.url, response)
                if 200 <= response.status_code < 300:
                    self._went_out(request)
                return response
            if api_limit.is_sign_in(request.url):
                return response  # the sign-in polls read this themselves
            wait, daily, _ = api_limit.read_refusal(service, response.headers, response.text)
            short = not daily and (wait is None or wait <= api_limit.SHORT_WAIT)
            if request.method not in RETRYABLE or not short or attempt == ATTEMPTS - 1:
                break
            time.sleep(wait if wait is not None else 0.3 * (2 ** attempt))
        api_limit.observe(request.url, response)
        if response.status_code == 429:
            self._save(request)
        return self._refused(request, response)

    @staticmethod
    def _save(request):
        """A write that did not go out because of a request limit: a watched mark of one movie or episode is kept (modules/outbox.py)."""
        if request.method != "POST" or not request.body:
            return
        service = api_limit.service_for(request.url)
        if service not in outbox.SERVICES:
            return
        try:
            body = json.loads(request.body)
        except (TypeError, ValueError):
            return
        outbox.capture(service, "POST", request.url, body, account=outbox.account_from_headers(request.headers, request.url))

    @staticmethod
    def _went_out(request):
        """A write the service accepted: an older saved change of the same thing must not be sent after it (modules/outbox.py)."""
        if request.method != "POST" or not request.body:
            return
        service = api_limit.service_for(request.url)
        if service not in outbox.SERVICES:
            return
        try:
            body = json.loads(request.body)
        except (TypeError, ValueError):
            return
        outbox.went_out(service, "POST", request.url, body)

    @staticmethod
    def _refused(request, response):
        if request.method in RETRYABLE:
            raise LimitPaused(f"{response.status_code} request limit", request=request)
        return response


def mount(session, forcelist, max_retry_after=15):
    """max_retry_after caps the wait urllib3 takes from a 413 / 503's Retry-After before each retry: without a cap a server that asks for an
    hour freezes the caller for four of them."""
    retry_class = _ServerErrorRetry
    if max_retry_after is not None:
        retry_class = type("_CappedServerErrorRetry", (_ServerErrorRetry,), {"max_retry_after": max_retry_after})
    retries = retry_class(total=4, backoff_factor=0.3, status_forcelist=[c for c in forcelist if c != 429])
    session.mount("https://", LimitAdapter(max_retries=retries, pool_maxsize=100))
    return session


def run_limit_probes():
    """After an announced limit has reset, send one counted request so "working again" shows even if nothing else asks."""
    for service in api_limit.probes_due():
        try:
            _probe(service)
        except Exception as e:
            g.log(f"ApiLimit: {service} check did not pass ({type(e).__name__})", "info")


def run_limit_check():
    """The service's look every few minutes (modules/limitWatch.py): the same two steps the maintenance cycle ends its limit part with."""
    run_limit_probes()
    from resources.lib.modules.outbox_send import send_saved

    send_saved()


def _probe(service):
    if service == "trakt" and g.trakt_active():
        from resources.lib.indexers.trakt import TraktAPI

        TraktAPI().get("sync/last_activities")
    elif service == "mdblist" and g.mdblist_active():
        from resources.lib.indexers.mdblist import MDBListAPI

        MDBListAPI().get("lists/user")
    elif service == "simkl" and g.simkl_active():
        from resources.lib.indexers.simkl import SimklAPI

        SimklAPI().get("sync/activities")
    elif service == "wetrakr" and g.wetrakr_active():
        from resources.lib.indexers.wetrakr import WeTrakrAPI

        WeTrakrAPI().user_request("GET", "/account/plan-usage")
