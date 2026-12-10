import os
import re
from urllib import parse

import xbmcvfs

from resources.lib.common import tools
from resources.lib.modules.globals import g

_INVALID_PATH_CHARS_RE = re.compile(r'[<>:"/\\|?*]')


def sanitize_path_component(name):
    if not name:
        return 'Unknown'
    name = str(name).strip().rstrip('.')
    name = _INVALID_PATH_CHARS_RE.sub('', name).strip()
    return name or 'Unknown'


def is_organize_enabled():
    return g.get_bool_setting('download.organize.enabled')


def _item_info(item_information):
    return (item_information or {}).get('info') or {}


def resolve_show_title(item_information):
    info = _item_info(item_information)
    title = info.get('tvshowtitle') or info.get('title') or 'Unknown'
    return sanitize_path_component(title)


def resolve_movie_title(item_information):
    info = _item_info(item_information)
    title = info.get('title') or 'Unknown'
    return sanitize_path_component(title)


def resolve_library_root(item_information):
    if not g.get_bool_setting('download.organize.splitLibrary'):
        return ''
    mediatype = _item_info(item_information).get('mediatype')
    is_anime = tools.is_anime_by_genre(item_information)
    if mediatype == g.MEDIA_EPISODE:
        return 'Anime' if is_anime else 'TV Shows'
    if mediatype == g.MEDIA_MOVIE:
        return 'Anime' if is_anime else 'Movies'
    return ''


def resolve_season_folder(item_information):
    if not g.get_bool_setting('download.organize.tvSeasonFolders'):
        return ''
    try:
        season = int(_item_info(item_information).get('season'))
    except (TypeError, ValueError):
        return ''
    return f'Season {season:02d}'


def build_download_subdir(item_information):
    if not is_organize_enabled() or not item_information:
        return ''
    info = _item_info(item_information)
    mediatype = info.get('mediatype')
    parts = []

    library_root = resolve_library_root(item_information)
    if library_root:
        parts.append(library_root)

    if mediatype == g.MEDIA_EPISODE:
        parts.append(resolve_show_title(item_information))
        season_folder = resolve_season_folder(item_information)
        if season_folder:
            parts.append(season_folder)
    elif mediatype == g.MEDIA_MOVIE:
        title = resolve_movie_title(item_information)
        if g.get_bool_setting('download.organize.movieYear'):
            year = info.get('year')
            if year:
                title = f'{title} ({year})'
        parts.append(title)
    else:
        return ''

    return os.path.join(*parts) if parts else ''


def ensure_directory(path):
    if path and not xbmcvfs.exists(path):
        xbmcvfs.mkdirs(tools.validate_path(path))


def join_download_path(storage_root, subdir, filename):
    storage_root = tools.validate_path((storage_root or '').rstrip('/\\'))
    filename = os.path.basename(parse.unquote(filename or ''))
    if subdir:
        dest_dir = os.path.join(storage_root, subdir.replace('/', os.sep))
        ensure_directory(dest_dir)
        return tools.validate_path(os.path.join(dest_dir, filename))
    ensure_directory(storage_root)
    return tools.validate_path(os.path.join(storage_root, filename))
