import re
from datetime import datetime
from urllib.parse import urlparse, urljoin
from typing import Optional, List

from ..models import JetExtractor, JetItem, JetLink, JetExtractorProgress
from .._core import get_session
from ..util import taifood_mint
from ..util.stream_proxy import get_stream_proxy

USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/89.0.4389.90 Safari/537.36'

BASE_URL = "https://nhlstreams.io"
NHLSTREAMS_NETLOC = "nhlstreams.io"
SMARTPLAYER_NETLOC = "piratecat.store"


class NhlStreams(JetExtractor):
    domains = [NHLSTREAMS_NETLOC, SMARTPLAYER_NETLOC]
    name = "NHL Streams"

    def get_items(self, params: Optional[dict] = None, progress: Optional[JetExtractorProgress] = None) -> List[JetItem]:
        items = []
        if self.progress_init(progress, items):
            return items
        headers = {
            'User-Agent': USER_AGENT,
            'Referer': f"{BASE_URL}/",
            'Origin': BASE_URL,
        }
        session = get_session(**headers)
        try:
            data = session.get(f"{BASE_URL}/api/live/nhl", timeout=self.timeout).json()
        except Exception:
            return items
        for game in (data.get("live_games") or []):
            status = (game.get("status") or "").upper()
            if status == "ENDED":
                continue
            home = game.get("home", "")
            away = game.get("away", "")
            title = f"{away} @ {home}".strip()
            if not title or title == "@":
                continue
            if self.progress_update(progress, title):
                return items
            starttime = None
            kickoff = game.get("kickoff_ms")
            if kickoff:
                try:
                    starttime = datetime.fromtimestamp(int(kickoff) / 1000)
                except Exception:
                    starttime = None
            # The site assigns the taifood/indianservers source to a variable
            # channel per game (not always ch01), so expose the first channel
            # as a seed and let get_link/get_links scan the channels to find it.
            addr = None
            for ln in (game.get("links") or []):
                addr = ln.get("URL")
                if addr:
                    break
            if not addr:
                continue
            icon = None
            if game.get("home_logo"):
                icon = urljoin(BASE_URL, game["home_logo"])
            items.append(JetItem(title=title, links=[JetLink(addr, links=False, name="Main")], starttime=starttime, icon=icon))
        return items

    def get_links(self, url: JetLink) -> List[JetLink]:
        iframe_src = self._find_taifood_iframe(url.address)
        if iframe_src:
            return self._resolve_taifood(iframe_src, url.name or "Main")
        return []

    def get_link(self, url: JetLink) -> Optional[JetLink]:
        iframe_src = self._find_taifood_iframe(url.address)
        if iframe_src:
            links = self._resolve_taifood(iframe_src, url.name or "Main")
            return links[0] if links else None
        return None

    def _channel_urls(self, page_url: str) -> List[str]:
        """Expand a smartplayer URL (…=ch0N) into the full ch01-ch07 set."""
        if re.search(r'=ch\d+', page_url):
            return [re.sub(r'=ch\d+', f'=ch{i:02d}', page_url) for i in range(1, 8)]
        return [page_url]

    def _find_taifood_iframe(self, page_url: str) -> Optional[str]:
        """Scan the game's channels for the one that embeds a taifood iframe."""
        session = get_session(**self._smartplayer_headers())
        for addr in self._channel_urls(page_url):
            iframe_src = self._iframe_from_smartplayer(addr, session=session)
            if iframe_src and taifood_mint.is_taifood_url(iframe_src):
                return iframe_src
        return None

    def _smartplayer_headers(self) -> dict:
        return {
            'User-Agent': USER_AGENT,
            'Referer': f"{BASE_URL}/",
            'Origin': BASE_URL,
        }

    def _iframe_from_smartplayer(self, page_url: str, session=None) -> Optional[str]:
        if session is None:
            session = get_session(**self._smartplayer_headers())
        try:
            resp = session.get(page_url, timeout=self.timeout)
            html = resp.text
        except Exception:
            return None
        m = re.search(r'<iframe[^>]+src=["\']([^"\']+)["\']', html)
        return m.group(1) if m else None

    def _resolve_taifood(self, iframe_url: str, link_name: str) -> List[JetLink]:
        links: List[JetLink] = []
        uri_name = taifood_mint.uri_name_from_iframe(iframe_url)
        if not uri_name:
            return links

        def _refresh_callback():
            fresh = taifood_mint.mint(uri_name)
            if not fresh:
                return None
            return {"url": fresh, "headers": taifood_mint.stream_headers()}

        stream_url = taifood_mint.mint(uri_name)
        if stream_url and not taifood_mint.verify_m3u8(stream_url):
            stream_url = taifood_mint.mint(uri_name)
        if not stream_url or not taifood_mint.verify_m3u8(stream_url):
            return links

        headers = taifood_mint.stream_headers()
        proxy = get_stream_proxy(
            "nhlstreams",
            headers,
            options={
                "cache_manifest": False,
                "proxy_absolute_urls": True,
                "strip_png": True,
                "user_agent": taifood_mint.STREAMED_TV_UA,
                "upstream_keep_alive": True,
                "prefetch_segments": True,
                # Segments are ~4 MB PNG-wrapped MPEG-TS, so a deeper buffer
                # rides out short upstream CDN stalls instead of starving the
                # decoder (3 -> 5 covers ~19s of content at ~3.8s/segment).
                "prefetch_depth": 5,
                "keep_alive": False,
            },
        )
        proxy_url = proxy.get_proxy_url(stream_url, headers, refresh_callback=_refresh_callback)
        links.append(JetLink(
            address=proxy_url,
            name=link_name,
            inputstream=taifood_mint.ffmpegdirect_live(),
            resolveurl=False,
        ))
        return links
