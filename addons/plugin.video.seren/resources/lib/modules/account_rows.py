"""The rows of an account window (Trakt, Simkl) as they were the last time the service could be read, to show while the service is paused or
unreachable (the same file layout and wording as TMDb Helper's script/method/account_info.py).

One small file per service in addon_data (account_info_<service>.json): the rows without their Status row, the time they were read and a
fingerprint of the signed-in token (never the token). A window shows them only for the account that is signed in now: another account, a renewed
token or an unknown sign-in shows only the Status row (and the saved username, as before).
"""
import json
import os
import time

from resources.lib.modules import api_limit, outbox


def who(token):
    """Who a sign-in belongs to, without keeping it ('' = unknown: nothing is kept or shown for it)."""
    return outbox.fingerprint(token)


def _path(service):
    return os.path.join(api_limit._folder(), f"account_info_{service}.json")  # pylint: disable=protected-access


def remember(service, items, token_owner):
    """Keep the rows of a window that was read from the service (the Status row is worked out each time)."""
    if not token_owner:
        return
    try:
        rows = [line for line in items if not line.startswith("Status:")]
        with open(_path(service), "w", encoding="utf-8") as handle:
            json.dump({"rows": rows, "read_at": int(time.time()), "who": token_owner}, handle)
    except (OSError, TypeError, ValueError):
        pass


def remembered(service, token_owner):
    """(rows, when) of the last read of this sign-in's window, ([], 0) when there is none."""
    if not token_owner:
        return [], 0
    try:
        with open(_path(service), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if data.get("who") != token_owner:
            return [], 0
        return [r for r in data.get("rows") or [] if isinstance(r, str)], int(data.get("read_at") or 0)
    except (OSError, TypeError, ValueError, AttributeError):
        return [], 0


def offline_items(service, reason, token_owner, saved_user=""):
    """The rows of a window that could not be read: the rows of the last read, else the saved username; then the Status row (paused until / offline)."""
    rows, read_at = remembered(service, token_owner)
    if not rows and saved_user:
        rows = [f"Username:  {saved_user}"]
    paused = api_limit.paused_text(service)
    items = list(rows)
    items.append(f"Status:  {paused}" if paused else f"Status:  Offline ({reason})")
    if read_at and len(items) > 1:
        items.append(f"Rows above:  as read {time.strftime('%Y-%m-%d %H:%M', time.localtime(read_at))}")
    return items
