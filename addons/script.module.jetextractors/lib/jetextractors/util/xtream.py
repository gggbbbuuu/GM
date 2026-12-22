import time
import requests
from ..tools import debug_log

def validate_xtream_credentials(address: str, username: str, password: str, timeout: int = 10) -> tuple:
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
        }
        resp = requests.get(
            f"{address}/player_api.php",
            params={"username": username, "password": password},
            headers=headers,
            timeout=timeout
        )
        if resp.status_code != 200:
            return False, f"HTTP {resp.status_code}"

        user_data = resp.json()
        if not isinstance(user_data, dict):
            return False, "Invalid response from player API"

        info = user_data.get("user_info", {})
        status = info.get("status")
        exp_date = info.get("exp_date")
        debug_log(f"[Xtream] Validation response for {address}: status={status}, exp_date={exp_date}")

        # A valid Xtream account always carries a status. A missing status
        # means player_api did not return usable account info (dead/expired
        # server, wrong endpoint, or credentials no longer recognized) - treat
        # it as invalid rather than blindly keeping the portal.
        if not status:
            return False, "No account status in response"

        # Treat explicitly dead account states as invalid.
        if status in ("Disabled", "Expired", "Banned"):
            return False, f"Account status: {status}"

        # Some servers report 'Active' while the account is already past expiry.
        if exp_date is not None:
            try:
                exp = int(float(exp_date))
                if exp > 0 and exp < time.time():
                    return False, "Account expired"
            except (ValueError, TypeError):
                pass

        return True, user_data
    except requests.exceptions.ConnectionError:
        return False, "Connection failed - host unreachable"
    except requests.exceptions.RequestException as e:
        return False, f"Request error: {e}"
    except Exception as e:
        return False, f"Error: {e}"


def get_xtream_channels(address: str, username: str, password: str, timeout: int = 15) -> list:
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "*/*",
        }
        resp = requests.get(
            f"{address}/panel_api.php",
            params={"username": username, "password": password},
            headers=headers,
            timeout=timeout
        )
        data = resp.json()
        if not isinstance(data, dict):
            return []

        channels = data.get("available_channels", {})
        if isinstance(channels, dict):
            channels = channels.values()

        return [
            {
                "stream_id": ch.get("stream_id"),
                "name": (ch.get("name") or "").strip(),
                "category_name": (ch.get("category_name") or "").strip(),
            }
            for ch in channels
            if ch.get("name", "").strip()
        ]
    except Exception as e:
        debug_log(f"[Xtream] Failed to fetch channels: {e}")
        return []


def build_xtream_stream_url(address: str, username: str, password: str, stream_id: int, proxy: bool = False) -> str:
    base_url = f"{address}/live/{username}/{password}/{stream_id}.m3u8"
    if proxy:
        base_url += f"?username={username}&password={password}"
    return base_url