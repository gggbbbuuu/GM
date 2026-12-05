"""Unified skip-segment orchestrator.

Routes to the appropriate data source based on content type:
- Anime episodes  → AniSkip + Anime-Skip (existing clients in modules/anime/)
- TV episodes     → TheIntroDB
- Movies          → TheIntroDB

For anime, TheIntroDB (which has community submissions for popular anime via TMDB ids) fills every segment type
that is switched on (skip.intro/recap/credits/preview) and that AniSkip / Anime-Skip did not supply. It never
overrides a type they found, and is not asked when nothing switched on is missing.

The handler runs lookups in a background thread and exposes a unified
`segments` dict with up to four keys (intro/recap/credits/preview), each
mapping to a list of `(start, end)` tuples in seconds (best-first). `end`
may be None for credits/preview when the segment runs to the end of the media.
"""

import threading

from resources.lib.modules.globals import g


def end_segment_plausible(start, duration):
    """True when a credits/preview segment starting at `start` seconds lies in the second half of a video `duration`
    seconds long. One in the first half is bad data (credits at 0:00 would open Playing Next or auto-skip at once);
    an unknown duration (0/None) gives False."""
    try:
        duration = float(duration or 0)
        start = float(start) if start is not None else 0.0
    except (TypeError, ValueError):
        return False
    return duration > 0 and start >= duration * 0.5


class SkipHandler:
    """Background-loaded skip-segment lookup for a single playback session.

    Usage:
        handler = SkipHandler(item_information, episode_number)
        handler.start()
        # ... in playback loop:
        if handler.ready:
            intro = handler.segments.get("intro")  # [(start, end), ...] or absent
            credits = handler.segments.get("credits")  # [(start, end), ...] or absent
            ...
    """

    def __init__(self, item_information, episode_number=None):
        self.item_information = item_information or {}
        try:
            self.episode_number = int(episode_number) if episode_number else 0
        except (TypeError, ValueError):
            self.episode_number = 0

        # Unified result map. Each value is a list of (start, end) tuples, end may be None.
        self.segments = {}

        # Per-segment data source label (for diagnostics): "aniskip" | "anime_skip" | "theintrodb"
        self.sources = {}

        self.ready = False
        # Films only: (scene during credits, scene after credits) from TMDB, None when unknown. Looked up AFTER the skip
        # segments (so skip overlays never wait for it); stingers_ready says the lookup is over, whatever the outcome.
        self.stingers = None
        self.stingers_ready = False
        self._thread = None
        self._info = self.item_information.get("info", {}) or {}
        self.is_anime = self._detect_anime()
        self.is_movie = self._info.get("mediatype") == g.MEDIA_MOVIE

    def start(self):
        """Spawn the background lookup thread."""
        self._thread = threading.Thread(target=self._resolve, daemon=True)
        self._thread.start()

    def wait(self, timeout=5):
        """Block until lookup completes or timeout elapses."""
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    # --- Backwards compatibility shims (anime/skip_handler.py interface) ---

    @property
    def intro_times(self):
        """Tuple (start, end) or None — preserved for legacy callers."""
        lst = self.segments.get("intro")
        return lst[0] if lst else None

    @property
    def outro_times(self):
        """Tuple (start, end) or None — anime 'outro' maps to 'credits'."""
        lst = self.segments.get("credits")
        return lst[0] if lst else None

    @property
    def source(self):
        """First source that produced data, or None."""
        for seg_type in ("intro", "credits", "recap", "preview"):
            src = self.sources.get(seg_type)
            if src:
                return src
        return None

    # --- Internals ---

    def _detect_anime(self):
        """Same heuristic used by anilist_mapping.get_anime_ids_for_item."""
        genres = self._info.get("genre") or []
        if not isinstance(genres, list):
            genres = [genres] if genres else []
        if any("anime" in str(item).lower() for item in genres):
            return True
        country = str(self._info.get("country_origin") or "").upper()
        has_animation = any("animation" in str(item).lower() for item in genres)
        if has_animation and country in ("JP", "JPN", "JAPAN"):
            return True
        return False

    def _missing_enabled_types(self):
        """Segment types switched on in the settings that no source has supplied yet."""
        return [t for t in ("intro", "recap", "credits", "preview")
                if t not in self.segments and g.get_bool_setting(f"skip.{t}")]

    def _anime_credits_ok(self, start):
        """Anime credits in the first half (by the metadata runtime) are dropped here, so TheIntroDB gets asked for
        credits instead; unknown runtime keeps them (the player applies the same rule against the real length)."""
        if not self._info.get("duration"):
            return True
        return end_segment_plausible(start, self._info.get("duration"))

    def _resolve(self):
        try:
            if self.is_anime and self.episode_number:
                self._resolve_anime()
                # TheIntroDB fills every switched-on type the anime sources left open (never overrides one they found)
                missing = self._missing_enabled_types()
                if missing:
                    g.log(f"SkipHandler: anime sources lack {missing}, asking TheIntroDB", "debug")
                    self._resolve_theintrodb()
            else:
                self._resolve_theintrodb()

            if self.segments:
                summary = ", ".join(
                    f"{k}={self.sources.get(k, '?')}" for k in self.segments
                )
                g.log(f"SkipHandler: resolved [{summary}]", "debug")
            else:
                g.log("SkipHandler: no skip data available", "debug")

        except Exception as e:
            g.log(f"SkipHandler error: {e}", "warning")
        finally:
            self.ready = True

        self._resolve_stingers()

    def _resolve_stingers(self):
        """Films: does TMDB say a scene follows during or after the credits? (feeds the Stay seated card)"""
        try:
            if self.is_movie and g.get_bool_setting("skip.staySeated", True):
                from resources.lib.modules.skip.stinger import get_stingers

                self.stingers = get_stingers(self._info.get("tmdb_id"))
                g.log(f"SkipHandler: credits scenes (during, after) = {self.stingers}", "debug")
        except Exception as e:
            g.log(f"SkipHandler: credits scene lookup failed: {e}", "debug")
        finally:
            self.stingers_ready = True

    def _resolve_anime(self):
        """AniSkip + Anime-Skip path. Maps anime op→intro, ed→credits, recap→recap."""
        try:
            from resources.lib.modules.anime.anilist_mapping import resolve_episode_entry

            # The entry (cour) the episode belongs to and its number inside it: both services count from 1 per entry
            resolved = resolve_episode_entry(self.item_information)
            if not resolved:
                return
            anime_ids, entry_episode = resolved

            mal_id = anime_ids.get("mal_id")
            anilist_id = anime_ids.get("anilist_id")

            if mal_id:
                self._try_aniskip(mal_id, entry_episode)

            if anilist_id and ("intro" not in self.segments or "credits" not in self.segments):
                self._try_anime_skip(anilist_id, entry_episode, self._is_first_entry(anilist_id, entry_episode))

        except Exception as e:
            g.log(f"SkipHandler anime resolve error: {e}", "debug")

    def _try_aniskip(self, mal_id, episode_number):
        try:
            from resources.lib.modules.anime.aniskip import get_segments

            for seg_type, (start, end) in get_segments(mal_id, episode_number).items():
                if seg_type in self.segments:
                    continue
                if seg_type == "credits" and not self._anime_credits_ok(start):
                    g.log(f"SkipHandler: AniSkip credits at {start}s lie in the first half, ignored", "debug")
                    continue
                self.sources[seg_type] = "aniskip"
                self.segments[seg_type] = [(start, end)]

        except Exception as e:
            g.log(f"AniSkip lookup failed: {e}", "debug")

    def _is_first_entry(self, anilist_id, entry_episode):
        """True for an episode of TV season 1 in the show's first entry, numbered the same inside it."""
        try:
            from resources.lib.modules.anime.anilist_mapping import get_anime_ids_for_item

            return (
                int(self._info.get("season")) == 1
                and int(entry_episode) == self.episode_number
                and str(anilist_id) == str(get_anime_ids_for_item(self.item_information).get("anilist_id"))
            )
        except Exception:
            return False

    def _try_anime_skip(self, anilist_id, episode_number, first_entry=False):
        try:
            from resources.lib.modules.anime.anime_skip import get_skip_times

            result = get_skip_times(anilist_id, episode_number, first_entry)
            if not result:
                return

            if "intro" not in self.segments and "intro" in result:
                self.sources["intro"] = "anime_skip"
                self.segments["intro"] = [(result["intro"]["start"], result["intro"]["end"])]

            if "credits" not in self.segments and "outro" in result and self._anime_credits_ok(result["outro"]["start"]):
                self.sources["credits"] = "anime_skip"
                self.segments["credits"] = [(result["outro"]["start"], result["outro"]["end"])]

        except Exception as e:
            g.log(f"Anime-Skip lookup failed: {e}", "debug")

    def _resolve_theintrodb(self):
        """Movies and TV episodes go through TheIntroDB."""
        try:
            from resources.lib.modules.skip.theintrodb import query_segments

            if self.is_movie:
                tmdb_id = self._info.get("tmdb_id")
                imdb_id = self._info.get("imdb_id")
                tvdb_id = self._info.get("tvdb_id")
            else:
                # An episode's own tmdb_id/imdb_id/tvdb_id identify the EPISODE, but TheIntroDB wants the SHOW's id
                # plus season/episode (the episode id returns 404, or worse another show's segments), so use the
                # show-level ids only and never fall back to the episode-level ones.
                tmdb_id = self._info.get("tmdb_show_id") or self._info.get("tvshow.tmdb_id")
                imdb_id = self._info.get("tvshow.imdb_id")
                tvdb_id = self._info.get("tvdb_show_id") or self._info.get("tvshow.tvdb_id")
            season = self._info.get("season") if not self.is_movie else None
            episode = self.episode_number if not self.is_movie else None

            if not tmdb_id and not imdb_id and not tvdb_id:
                g.log("SkipHandler: no TMDB, IMDb or TVDB id available", "debug")
                return

            api_key = (g.get_setting("skip.theIntroDbApiKey") or "").strip() or None

            # duration in info is Kodi seconds; the API takes milliseconds
            duration_sec = self._info.get("duration")
            try:
                duration_ms = int(duration_sec) * 1000 if duration_sec else None
            except (TypeError, ValueError):
                duration_ms = None

            data = query_segments(
                tmdb_id=tmdb_id,
                imdb_id=imdb_id,
                tvdb_id=tvdb_id,
                season=season,
                episode=episode,
                is_movie=self.is_movie,
                api_key=api_key,
                duration_ms=duration_ms,
            )
            if not data:
                return

            for seg_type in ("intro", "recap", "credits", "preview"):
                if seg_type in self.segments:
                    continue  # don't override anime API data
                segs = data.get(seg_type) or []
                if not segs:
                    continue
                tuples = []
                for seg in segs:
                    start = seg.get("start") if seg.get("start") is not None else 0.0
                    end = seg.get("end")  # may be None for credits/preview
                    tuples.append((start, end))
                self.sources[seg_type] = "theintrodb"
                self.segments[seg_type] = tuples

        except Exception as e:
            g.log(f"TheIntroDB lookup failed: {e}", "debug")
