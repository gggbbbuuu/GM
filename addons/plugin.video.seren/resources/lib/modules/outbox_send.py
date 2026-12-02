"""Sends the changes saved while MDBList, Simkl or WeTrakr was paused (modules/outbox.py). Called from the maintenance loop, right
after the request-limit check, so a restored service gets its saved changes before the next bridge run or list sync."""
from resources.lib.modules import api_limit, outbox
from resources.lib.modules.globals import g


class OutboxSender:
    def __init__(self):
        self._api = {}
        self._activities = {}  # service -> its last_activities as read before the first send of this run (None = could not be read)
        self._lists = {}  # service -> its own lists (GET lists/user) as read before the first send of this run

    def _client(self, service):
        """Seren's own client of the service, or None when the service is off or nobody is signed in to it."""
        if service in self._api:
            return self._api[service]
        client = None
        try:
            if service == "mdblist" and g.mdblist_active():
                from resources.lib.indexers.mdblist import MDBListAPI

                client = MDBListAPI()
            elif service == "simkl" and g.simkl_active():
                from resources.lib.indexers.simkl import SimklAPI

                client = SimklAPI()
            elif service == "wetrakr" and g.wetrakr_active():
                from resources.lib.indexers.wetrakr import WeTrakrAPI

                client = WeTrakrAPI()
        except Exception as e:
            g.log(f"Outbox: {service} client not made - {type(e).__name__}", "warning")
        self._api[service] = client
        return client

    def account(self, service, lookup=True):
        """Who is signed in. lookup=False asks nobody (a remembered MDBList id or nothing): used while a list is built."""
        client = self._client(service)
        if client is None:
            return ""
        if service == "wetrakr":
            token = client._usable_token()
            return outbox.account_from_headers({"Authorization": f"Bearer {token}"} if token else {}, "https://api.wetrakr.com/")
        url = "https://api.mdblist.com/sync/watched" if service == "mdblist" else "https://api.simkl.com/sync/history"
        if service == "mdblist" and not client.access_token and client.api_key:
            url += f"?apikey={client.api_key}"
        return outbox.account_from_headers(client._get_headers(), url, lookup=lookup)

    def reset_local(self, service):
        """Saved marks were dropped without being sent: the next read of the service rebuilds the local tables (outbox.send_due calls this)."""
        from resources.lib.modules import outbox_overlay

        outbox_overlay.reset_local(service)

    def _check_list(self, service, client, entry):
        """Simkl / WeTrakr: look the title up before a saved Plan to Watch add is sent (the add would move it). None = send it."""
        if service == "wetrakr":
            verdict = outbox.wetrakr_list_check(client.get_list, entry)
        else:
            response = client.post("sync/watched", outbox.simkl_check_payload(entry))
            reply = None
            if response is not None and response.ok:
                try:
                    reply = response.json()
                except ValueError:
                    reply = None
            verdict = outbox.simkl_list_check(reply, entry)
            if verdict == "failed" and response is not None and response.status_code == 429:
                return "refused"
        if verdict == "failed" and api_limit.blocked_until(service):
            return "refused"
        return verdict

    def _read_activities(self, service, client):
        """The service's last_activities (MDBList: an address that is not counted against the daily limit; WeTrakr: one counted read), or None."""
        try:
            if service == "simkl":  # the stamps of a saved resume point (a title's own pause cannot be asked for without a list read)
                data = client.get_json_or_raise("sync/activities")
            else:
                data = client.get_json("/sync/last_activities" if service == "wetrakr" else "sync/last_activities")
            return data if isinstance(data, dict) else None
        except Exception as e:  # pylint: disable=broad-except
            g.log(f"Outbox: {service} last_activities not read - {type(e).__name__}", "warning")
            return None

    def _post_json(self, service, client, parts, payload, label):
        """(result, data): result is None when the service answered with something that can be read (data), else 'refused' or 'failed'."""
        response = client.post("/".join(parts), payload)
        if response is None:
            return ("refused" if api_limit.blocked_until(service) else "failed"), None
        if response.status_code == 429:
            return "refused", None
        if not response.ok:
            g.log(f"Outbox: {label}: HTTP {response.status_code}", "warning")
            return "failed", None
        try:
            data = response.json()
        except ValueError:
            data = {}
        return None, data

    def _wetrakr_post(self, client, path, payload, label):
        """A WeTrakr write as a sender result: 'ok', 'already', 'refused' or 'failed' (200 answers carry refusals in `errored`)."""
        from resources.lib.gui.wetrakr_manager import read_outcome

        response = client.user_request("POST", path, body=payload)
        if response is None:
            return "refused" if api_limit.blocked_until("wetrakr") else "failed"
        if response.status_code == 429:
            return "refused"
        status, detail = read_outcome(response)
        g.log(f"Outbox: {label}: {status} {detail}", "info")
        return {"ok": "ok", "already": "already"}.get(status, "failed")

    def _simkl_lookup(self, client, entry):
        """POST sync/watched (a lookup that changes nothing) for a saved Simkl movie / episode / anime episode (outbox.simkl_lookup: the ids and numbers
        that were saved): the parsed reply, or None; 'refused' when a limit answered."""
        body, params = outbox.simkl_lookup(entry)
        response = client.post("sync/watched", body, **params)
        if response is not None and response.status_code == 429:
            return "refused"
        if response is None or not response.ok:
            return "refused" if api_limit.blocked_until("simkl") else None
        try:
            return response.json()
        except ValueError:
            return None

    def _send_unwatch(self, service, client, entry):
        """A saved unwatched mark. The stamps were read before the first send of the run, so that what this run itself sends cannot make a later
        one look changed."""
        label = f"{service} {entry.get('key')}"
        if service == "simkl":
            reply = self._simkl_lookup(client, entry)
            if reply == "refused":
                return "refused"
            verdict = outbox.simkl_unwatch_check(reply, entry)
            if verdict is None and outbox.stamp_kind(service, entry):  # a whole show: also no list / rating change on Simkl since
                verdict = outbox.stamp_check(service, self._activities.get(service), entry)
        else:
            verdict = outbox.stamp_check(service, self._activities.get(service), entry)
        if verdict is not None:
            g.log(f"Outbox: {label}: unwatched mark not sent ({verdict})", "info")
            return verdict
        if service == "wetrakr":
            if entry.get("media") in outbox.WIDE and outbox.resume_point_safe(self._activities.get(service), entry):
                from resources.lib.gui.wetrakr_manager import WeTrakrManager  # the paused rows of the episodes inside it first

                WeTrakrManager("").drop_resume_points_in_scope(entry["tmdb"], seasons=None if entry["media"] == "show" else [entry["season"]])
            body = outbox.playing_payload(entry)
            if body and outbox.resume_point_safe(self._activities.get(service), entry):  # the paused row first (like the menu): 404 = nothing paused, not an error;
                # a resume point made on another device since the user's action is kept
                try:
                    client.user_request("DELETE", "/scrobble/playing", body=body)
                except Exception as e:  # pylint: disable=broad-except
                    g.log(f"Outbox: {label}: resume point not deleted - {type(e).__name__}", "info")
            return self._wetrakr_post(client, "/" + "/".join(outbox.unwatch_path(service)), outbox.build_payload(service, entry), label)
        error, data = self._post_json(service, client, outbox.unwatch_path(service), outbox.build_payload(service, entry), label)
        if error:
            return error
        result = outbox.removal_outcome(service, data)
        g.log(f"Outbox: {label}: unwatched mark {result}", "info")
        return result

    def _send_unrate(self, service, client, entry):
        """A saved removal of a rating (nothing is looked up: removing a rating that is gone is 'already')."""
        label = f"{service} {entry.get('key')}"
        payload = outbox.build_payload(service, entry)
        if service == "wetrakr":
            return self._wetrakr_post(client, "/" + "/".join(outbox.UNRATE_PATHS[service]), payload, label)
        error, data = self._post_json(service, client, outbox.UNRATE_PATHS[service], payload, label)
        if error:
            return error
        result = outbox.removal_outcome(service, data)
        g.log(f"Outbox: {label}: rating removal {result}", "info")
        return result

    def _simkl_plantowatch_rows(self, client, entry):
        """The Plan to Watch list of Simkl that holds this title's type (a show: the shows and the anime lists), or None when it cannot be read.
        An empty list is answered with null."""
        parts = (("movies", "movies"),) if entry["target"] == "movie" else (("shows", "shows"), ("anime", "anime"))
        rows = []
        for bucket, group in parts:
            try:
                data = client.get_json_or_raise(f"sync/all-items/{bucket}/plantowatch")
            except Exception as e:  # pylint: disable=broad-except
                g.log(f"Outbox: simkl {bucket} plan to watch list not read - {type(e).__name__}", "warning")
                return None
            if data is None:
                continue
            if not isinstance(data, dict) or not isinstance(data.get(group), list):
                return None
            rows.extend(data[group])
        return rows

    def _send_resume(self, service, client, entry):
        """A saved resume point (a pause). Not sent when anything was paused or watched on the service since (the stamps cover the whole account:
        a pause of this title elsewhere cannot be told from another title's), so a stale position never replaces a newer one or puts a finished title
        back among those in progress."""
        label = f"{service} {entry.get('key')}"
        verdict = outbox.stamp_check(service, self._activities.get(service), entry)
        if verdict == "failed":  # the stamps could not be read: a resume point that cannot be shown to be current is dropped, the marks are not held for it
            verdict = "refused" if api_limit.blocked_until(service) else "conflict"
        if verdict is not None:
            g.log(f"Outbox: {label}: resume point not sent ({verdict})", "info")
            return verdict
        body = outbox.resume_payload(entry)
        if service == "wetrakr":  # an answer of 200 can carry "Already watched!" in `errored`: that is 'already'
            return self._wetrakr_post(client, "/" + "/".join(outbox.RESUME_PATH), body, label)
        error, data = self._post_json(service, client, outbox.RESUME_PATH, body, label)
        if error:
            return error
        g.log(f"Outbox: {label}: resume point sent", "info")
        return "ok"

    def _send_list_removal(self, service, client, entry):
        """A saved removal of one title from a list."""
        label = f"{service} {entry.get('key')}"
        payload = outbox.build_payload(service, entry)
        parts = outbox.list_path(service, entry)
        if service == "mdblist":  # a removal from its watchlist / collection is not sent when the list changed since the user's action
            verdict = outbox.stamp_check(service, self._activities.get(service), entry)
            if verdict is not None:
                g.log(f"Outbox: {label}: removal not sent ({verdict})", "info")
                return verdict
        if service == "simkl":
            rows = self._simkl_plantowatch_rows(client, entry)
            if rows is None and api_limit.blocked_until(service):
                return "refused"
            verdict = outbox.simkl_removal_check(rows, entry)
            if verdict is not None:
                g.log(f"Outbox: {label}: removal not sent ({verdict})", "info")
                return verdict
        if service == "wetrakr":
            return self._wetrakr_post(client, "/" + "/".join(parts), payload, label)
        error, data = self._post_json(service, client, parts, payload, label)
        if error:
            return error
        result = outbox.removal_outcome(service, data, lenient=True)
        g.log(f"Outbox: {label}: list removal {result}", "info")
        return result

    def _read_lists(self, client):
        """MDBList's lists/user as it is now, or None."""
        try:
            data = client.get_json("lists/user")
            return data if isinstance(data, list) else None
        except Exception as e:  # pylint: disable=broad-except
            g.log(f"Outbox: mdblist lists not read - {type(e).__name__}", "warning")
            return None

    def _send_custom(self, service, client, entry):
        """A saved add to / removal from one of the user's own MDBList lists. A removal is checked against the list's own stamp."""
        label = f"{service} {entry.get('key')}"
        if entry.get("op") == "remove":
            verdict = outbox.custom_check(self._lists.get(service), entry)
            if verdict == "later" and api_limit.blocked_until(service):
                return "refused"
            if verdict is not None:
                g.log(f"Outbox: {label}: removal not sent ({verdict})", "info")
                return verdict
        response = client.post("/".join(outbox.list_path(service, entry)), outbox.build_payload(service, entry))
        if response is None:
            return "refused" if api_limit.blocked_until(service) else "failed"
        if response.status_code == 429:
            return "refused"
        if response.status_code == 404:
            g.log(f"Outbox: {label}: the list is no longer there", "info")
            return "unknown"
        if not response.ok:
            g.log(f"Outbox: {label}: HTTP {response.status_code}", "warning")
            return "failed"
        try:
            data = response.json()
        except ValueError:
            data = None
        result = outbox.custom_outcome(data, entry)
        g.log(f"Outbox: {label}: list change {result}", "info")
        return result

    def send(self, service, entry):
        """'ok', 'already', 'unknown', 'conflict' (a list add, a removal or an unwatched mark the service changed since), 'refused' (a limit again),
        'hold' (nothing is sent to this service now) or 'failed'."""
        if service in ("mdblist", "wetrakr", "simkl") and service not in self._activities and outbox.pending_stamped(service):
            client = self._client(service)
            if client is not None:
                self._activities[service] = self._read_activities(service, client)
        if service not in self._lists and outbox.pending_list_checks(service):  # before the first send: any list write moves the list's stamp
            client = self._client(service)
            if client is not None:
                self._lists[service] = self._read_lists(client)
        if service in self._activities and outbox.stamps_unreadable(service, self._activities[service]):
            g.log(f"Outbox: {service}: stamp not readable, nothing sent this run (a removal that depends on it is waiting)", "info")
            return "hold"  # what this run would send moves the stamp, and a retried removal would then look changed
        if entry.get("media") == "resume":
            client = self._client(service)
            return self._send_resume(service, client, entry) if client is not None else "failed"
        if outbox.is_custom(entry):
            client = self._client(service)
            return self._send_custom(service, client, entry) if client is not None else "failed"
        op = entry.get("op")
        if op in ("unwatch", "unrate", "remove"):
            client = self._client(service)
            if client is None:
                return "failed"
            return {"unwatch": self._send_unwatch, "unrate": self._send_unrate, "remove": self._send_list_removal}[op](service, client, entry)
        result = self._send(service, entry)
        if result in ("ok", "already") and service == "simkl" and entry.get("media") == "list" and entry.get("target") == "movie":
            self._unwatch_locally(entry)
        return result

    @staticmethod
    def _unwatch_locally(entry):
        """Simkl marks a movie unwatched when it goes to Plan to Watch, and Seren's Simkl read only ever adds completed movies: without this
        the local copy would keep it watched (the menu does the same after a live change)."""
        try:
            from resources.lib.database.simkl_sync import SimklSyncDatabase

            SimklSyncDatabase().mark_movie_unwatched_locally(entry["tmdb"])
        except Exception as e:  # pylint: disable=broad-except
            g.log(f"Outbox: simkl {entry.get('key')} local copy not updated - {type(e).__name__}", "warning")

    def _send(self, service, entry):
        """The send itself."""
        client = self._client(service)
        if client is None:
            return "failed"
        payload = outbox.build_payload(service, entry)
        label = f"{service} {entry.get('key')}"
        listed = entry.get("media") == "list"
        completing = bool(outbox.mark_path(entry))  # Simkl: a whole show set watched through add-to-list "completed"
        if completing or outbox.stamp_kind(service, entry) == "show_complete":  # a whole show set watched through history is checked like 'completed'
            verdict = outbox.stamp_check(service, self._activities.get(service), entry)
            if verdict is not None:
                g.log(f"Outbox: {label}: not sent ({verdict})", "info")
                return verdict
        if listed and service != "mdblist":
            verdict = self._check_list(service, client, entry)
            if verdict is not None:
                g.log(f"Outbox: {label}: not sent ({verdict})", "info")
                return verdict
        if service == "wetrakr":
            from resources.lib.gui.wetrakr_manager import read_outcome

            response = client.user_request("POST", "/sync/ratings" if entry.get("media") == "rate" else "/sync/tracking", body=payload)
            if response is None:
                return "refused" if api_limit.blocked_until("wetrakr") else "failed"
            if response.status_code == 429:
                return "refused"
            status, detail = read_outcome(response)
            g.log(f"Outbox: {label}: {status} {detail}", "info")
            return {"ok": "ok", "already": "already"}.get(status, "failed")
        if listed:
            path = "/".join(outbox.list_path(service, entry))
            response = client.post(path, payload)
            if service == "simkl" and entry.get("alts") and (response is None or response.status_code == 400):
                for other in outbox.list_payloads(service, entry)[1:]:  # Simkl names Dropped per login: the other word
                    response = client.post(path, other)
                    if response is not None and response.ok:
                        break
        elif completing:
            response = client.post("/".join(outbox.mark_path(entry)), payload)
        elif entry.get("media") == "rate":
            response = client.post("sync/ratings", payload)
        else:
            response = client.post("sync/watched" if service == "mdblist" else "sync/history", payload)
        if response is None:
            return "refused" if api_limit.blocked_until(service) else "failed"
        if response.status_code == 429:
            return "refused"
        if not response.ok:
            g.log(f"Outbox: {label}: HTTP {response.status_code}", "warning")
            return "failed"
        try:
            data = response.json()
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        if service == "simkl":
            if any((data.get("not_found") or {}).get(k) for k in ("movies", "shows", "episodes", "anime")):
                g.log(f"Outbox: {label}: Simkl did not recognise the title", "info")
                return "unknown"
            added = data.get("added") or {}
            if any(added.get(k) for k in ("movies", "shows", "episodes", "anime")):
                return "ok"
            return "failed" if listed or completing else "already"  # add-to-list echoes what it added: nothing echoed is not "already"
        updated = data.get("updated") or {}
        missing = data.get("not_found") or data.get("notFound")
        missing = any(missing.values()) if isinstance(missing, dict) else bool(missing)  # {"movies": 0, ...} names nothing
        if not any(updated.get(k) for k in ("movies", "shows", "seasons", "episodes")) and missing:
            g.log(f"Outbox: {label}: MDBList did not recognise the title", "info")
            return "unknown"
        return "ok"


def send_saved():
    """Cheap when nothing is saved (one small file read)."""
    if not outbox.pending():
        return
    g.log(f"Outbox: {outbox.pending()} saved change(s), sending those of services that answer again", "info")
    outbox.send_due(OutboxSender())
