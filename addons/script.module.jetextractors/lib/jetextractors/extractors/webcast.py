import re
from urllib.parse import urlparse, urljoin
from datetime import datetime, timedelta
from bs4 import BeautifulSoup
from ..models import *
from .._core import get_session, fetch_page

USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/89.0.4389.90 Safari/537.36'

NBA_DOMAIN = "nbawebcast.io"


class WebcastGrouped(JetExtractor):
    domains = ["nbawebcast.io", "mlbwebcast.com", "slapstreams.com", "nflwebcast.com"]
    name = "Webcast Grouped"
    
    
    def get_items(self, params: Optional[dict] = None, progress: Optional[JetExtractorProgress] = None) -> List[JetItem]:
        items = []
        if self.progress_init(progress, items):
            return items
        if params is None:
            items.append(JetItem(title="NBA", links=[], params={"league": "NBA", "index": "0"}))
            items.append(JetItem(title="MLB", links=[], params={"league": "MLB", "index": "1"}))
            items.append(JetItem(title="NHL", links=[], params={"league": "NHL", "index": "2"}))
            items.append(JetItem(title="NFL", links=[], params={"league": "NFL", "index": "3"}))
        
        else:
            league = params["league"]
            index = int(params["index"])
            domain = self.domains[index]
            if NBA_DOMAIN in domain:
                return self._nba_items(progress)
            base_url = f"https://{domain}"
            headers = {
                'User-Agent': USER_AGENT,
                'Referer': base_url,
                'Origin': base_url
            }
            session = get_session(**headers)
            response = session.get(base_url, timeout=self.timeout)
            soup = BeautifulSoup(response.text, "html.parser")
            for game in soup.select("tr.singele_match_date "):
                
                if "mdatetitle" in game.attrs["class"]:
                    continue
                    
                try:
                    teamvs = game.select_one("td.teamvs")
                    name = teamvs.text
                    mtdate = teamvs.find(class_="mtdate").text
                    name = name.replace(mtdate, '').replace('  ', ' ').strip()
                except:
                    name = " ".join(game.select_one("td.teamvs").text.strip().replace("  ", " ").split(" ")[:3])
                    
                if self.progress_update(progress, name):
                    return items
                    
                icon = game.select_one("img").get("src")
                game_time = game.select_one("td.matchtime").text.strip().split(":")
                hour = int(game_time[0])
                if hour < 12:
                    hour = hour + 12 #assume PM game
                minute = int(game_time[1])
                local_dt = datetime.now().replace(hour=hour, minute=minute)
                offset = datetime.now().astimezone().utcoffset()
                utc_time = local_dt - offset
                link = game.find(class_="btn btn-info").get("href")
                if link:
                    items.append(JetItem(name, links=[JetLink(link, links=True)], icon=icon, starttime=utc_time, league=league))
        return items
        
        
    def _nba_items(self, progress: Optional[JetExtractorProgress] = None) -> List[JetItem]:
        items = []
        base_url = f"https://{NBA_DOMAIN}"
        headers = {
            'User-Agent': USER_AGENT,
            'Referer': f"{base_url}/",
            'Origin': base_url
        }
        session = get_session(**headers)
        try:
            response = session.get(f"{base_url}/api/games?includeYesterday=true", timeout=self.timeout)
            games = response.json()
        except Exception:
            return items
        if not isinstance(games, list):
            return items
        for game in games:
            names = game.get("names", {})
            title = f"{names.get('a', '')} vs {names.get('h', '')}".strip()
            if title in ("vs", ""):
                title = f"{game.get('a', '')} @ {game.get('h', '')}".strip()
            game_id = game.get("id")
            if not game_id:
                continue
            if self.progress_update(progress, title):
                return items
            starttime = None
            date = game.get("date")
            if date:
                try:
                    starttime = datetime.fromisoformat(str(date).replace("Z", "+00:00"))
                except Exception:
                    starttime = None
            stream_url = f"{base_url}/stream/{game_id}"
            items.append(JetItem(title=title, links=[JetLink(stream_url, links=True, name=title)], starttime=starttime, league="NBA"))
        return items
    
    
    def _nba_stream_link(self, s: dict, headers: dict) -> Optional[JetLink]:
        addr = s.get("link") or s.get("embedUrl")
        if not addr:
            return None
        name = s.get("name") or f"Stream {s.get('streamNo', 1)}"
        if s.get("link"):
            return JetLink(addr, name=name, headers=headers, inputstream=JetInputstreamFFmpegDirect.default())
        return JetLink(addr, name=name, headers=headers, resolveurl=True)
    
    
    def _nba_links(self, url: JetLink) -> List[JetLink]:
        links = []
        parsed = urlparse(url.address)
        base = f"https://{parsed.netloc}"
        headers = {
            'User-Agent': USER_AGENT,
            'Referer': f"{base}/",
            'Origin': base
        }
        session = get_session(**headers)
        m = re.search(r"/stream/([^/?#]+)", parsed.path)
        if not m:
            return links
        game_id = m.group(1)
        try:
            summary = session.get(f"{base}/api/games/{game_id}/summary", timeout=self.timeout).json()
        except Exception:
            return links
        for key in ("homeStream", "awayStream"):
            st = summary.get(key)
            if st:
                link = self._nba_stream_link(st, headers)
                if link:
                    links.append(link)
        for av in summary.get("availableStreams", []) or []:
            source = av.get("source")
            match_id = av.get("matchId")
            if not source or not match_id:
                continue
            try:
                streams = session.get(f"{base}/api/games-with-streams/streams/{source}/{match_id}", timeout=self.timeout).json()
            except Exception:
                continue
            for s in streams or []:
                link = self._nba_stream_link(s, headers)
                if link:
                    links.append(link)
        return links
    
    
    def _nba_link(self, url: JetLink) -> Optional[JetLink]:
        links = self._nba_links(url)
        return links[0] if links else None
    
    
    def get_links(self, url: JetLink) -> List[JetLink]:
        links = []
        parsed = urlparse(url.address)
        if NBA_DOMAIN in parsed.netloc:
            return self._nba_links(url)
        referer = f'https://{parsed.netloc}'
        headers = {
            'User-Agent': USER_AGENT,
            'Referer': referer,
            'Origin': referer
        }
        session = get_session(**headers)
        response = session.get(url.address, timeout=self.timeout)
        soup = BeautifulSoup(response.text, "html.parser")
        container = soup.find("div", id="multistmb")
        if container:
            for _, a_tag in enumerate(container.find_all("a")[:2]):
                link = a_tag.get("href")
                name = a_tag.get_text(strip=True)
                links.append(JetLink(name=name, address=link))
        return links
    
    def get_link(self, url: JetLink) -> JetLink:
        parsed = urlparse(url.address)
        if NBA_DOMAIN in parsed.netloc:
            return self._nba_link(url)
        referer = f'https://{parsed.netloc}'
        headers = {
            'User-Agent': USER_AGENT,
            'Referer': referer,
            'Origin': referer
        }
        session = get_session(**headers)
        response = session.get(url.address, timeout=self.timeout)
        text = response.text

        # Game page: pick the first stream source, then resolve it
        soup = BeautifulSoup(text, "html.parser")
        container = soup.find("div", id="multistmb")
        if container:
            first_a = container.find("a")
            if first_a:
                stream_url = first_a.get("href")
                if stream_url:
                    return self.get_link(JetLink(urljoin(url.address, stream_url), headers=headers))

        # Stream page: _d array -> check_stream.php -> JSON url
        match = re.search(r"_d\s*=\s*\[([^\]]*)\]", text)
        if match:
            parts = [p.strip().strip("'\"") for p in match.group(1).split(",")]
            if len(parts) >= 3:
                check_path = parsed.path.rsplit("/", 1)[0] + "/check_stream.php"
                check_url = f"{parsed.scheme}://{parsed.netloc}{check_path}?id={parts[0]}&ts={parts[1]}&pt={parts[2]}"
                try:
                    check_response = session.get(check_url, timeout=self.timeout)
                    data = check_response.json()
                    m3u8 = data.get("url")
                    if m3u8:
                        return JetLink(m3u8, headers=headers, inputstream=JetInputstreamFFmpegDirect.default())
                except Exception:
                    pass

        # Fallback: old source: '...' pattern
        match = re.search(r"source:\s*'([^']+)'", text)
        if not match:
            return None
        m3u8 = match.group(1)
        return JetLink(m3u8, headers=headers, inputstream=JetInputstreamFFmpegDirect.default())


class Webcast(WebcastGrouped):
    domains = ["nbawebcast.io", "mlbwebcast.com", "slapstreams.com", "nflwebcast.com"]
    name = "Webcast"
    
    
    def get_items(self, params: Optional[dict] = None, progress: Optional[JetExtractorProgress] = None) -> List[JetItem]:
        items = []
        if self.progress_init(progress, items):
            return items
        for domain in self.domains:
            if self.progress_update(progress, domain):
                return items

            if NBA_DOMAIN in domain:
                items.extend(self._nba_items(progress))
                continue

            r = fetch_page(f"https://{domain}")
            soup = BeautifulSoup(r, "html.parser")
            for game in soup.select("tr.singele_match_date "):
                if "mdatetitle" in game.attrs["class"]:
                    continue
                
                try:
                    teamvs = game.select_one("td.teamvs")
                    name = teamvs.text
                    mtdate = teamvs.find(class_="mtdate").text
                    name = name.replace(mtdate, '').replace('  ', ' ').strip()
                except:
                    name = " ".join(game.select_one("td.teamvs").text.strip().replace("  ", " ").split(" ")[:3])
                    
                if domain == self.domains[0]:
                    sport = "NBA"
                    name = f"[COLORaqua]{sport}: [/COLOR]" + name
                elif domain == self.domains[1]:
                    sport = "MLB"
                    name = f"[COLORorange]{sport}: [/COLOR]" + name
                elif domain == self.domains[2]:
                    sport = "NHL"
                    name = f"[COLORyellow]{sport}: [/COLOR]" + name
                elif domain == self.domains[3]:
                    sport = "NFL"
                    name = f"[COLORlime]{sport}: [/COLOR]" + name    
                game_time = game.select_one("td.matchtime").text.strip().split(":")
                game_icon = game.select_one("img").get("src")
                hour = int(game_time[0])
                minute = int(game_time[1])
                utc_time = datetime.now().replace(hour=hour, minute=minute) + timedelta(hours=17)
                href = game.find("a").get("href")
                items.append(JetItem(title=name, starttime=utc_time, icon=game_icon, links=[JetLink(href, links=True)]))
                
        return items
