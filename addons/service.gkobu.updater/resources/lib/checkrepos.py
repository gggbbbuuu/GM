# -*- coding: utf-8 -*-
"""
Έλεγχος πόσο αποκρίνονται τα εγκατεστημένα repositories.

Δεν περνάει από το UpdateAddonRepos() του Kodi (αργό, σειριακό, μία φορά για όλα μαζί).
Διαβάζει τη διεύθυνση ελέγχου κατευθείαν από το addon.xml κάθε repository και τη δοκιμάζει
παράλληλα, ώστε να φανεί ποιο αργεί ή δεν αποκρίνεται καθόλου.

Την απάντηση "διαβάζεται ή όχι" τη δίνει το ίδιο το Kodi (xbmcvfs), με το δικό του User-Agent,
τα πιστοποιητικά, το proxy και το IPv4/IPv6 που ρυθμίζει, γιατί αυτό μετράει για τις ενημερώσεις.
Το requests χρησιμεύει μόνο για να εξηγήσει ΓΙΑΤΙ απέτυχε.
"""
import json
import os
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import xbmc
import xbmcgui
import xbmcvfs

from resources.lib import busy, ui

FAST = 5          # δευτερόλεπτα για να κατέβει το αρχείο: πάνω από αυτό, "αργό"
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 15
WORKERS = 10


def log(text):
    xbmc.log('[service.gkobu.updater] repositories: %s' % text, xbmc.LOGINFO)


def installed_repos():
    """[(addonid, name, φάκελος), ...] όσα repositories είναι εγκατεστημένα και ενεργά."""
    request = {'jsonrpc': '2.0', 'id': 1, 'method': 'Addons.GetAddons',
               'params': {'type': 'xbmc.addon.repository', 'properties': ['name', 'enabled', 'path']}}
    try:
        addons = json.loads(xbmc.executeJSONRPC(json.dumps(request)))['result'].get('addons') or []
    except Exception as e:
        log('cannot list the repositories: %r' % e)
        return []
    return [(a['addonid'], ui.plain(a.get('name')) or a['addonid'], a.get('path') or '') for a in addons if a.get('enabled')]


def repo_url(addonid, folder=''):
    """
    Η διεύθυνση ελέγχου του repository, από το ίδιο του το addon.xml.
    (url, παλιό_σχήμα). url είναι None αν δεν βρεθεί κανένα directory.
    """
    # ο φάκελος δίνεται από το Kodi: τα επίσημα repositories δεν βρίσκονται στο home/addons
    path = os.path.join(folder or 'special://home/addons/%s' % addonid, 'addon.xml')
    try:
        with xbmcvfs.File(path) as f:
            text = f.read()
        root = ET.fromstring(text.encode('utf-8'))
    except Exception as e:
        log('%s: cannot read addon.xml (%r)' % (addonid, e))
        return None, False
    ext = root.find(".//extension[@point='xbmc.addon.repository']")
    if ext is None:
        return None, False
    dirs = ext.findall('dir')
    old_schema = not dirs
    info = (dirs[0] if dirs else ext).find('info')
    if info is None or not (info.text or '').strip():
        return None, old_schema
    return info.text.strip(), old_schema


def kodi_reads(url, tag):
    """
    (κατέβηκε από το Kodi, δευτερόλεπτα). Το Kodi το αντιγράφει στο temp, όπως κατεβάζει τα αρχεία των repositories.
    Δεν διαβάζουμε "το πρώτο byte" κατευθείαν από τη διεύθυνση: όταν ο server δεν δηλώνει μήκος
    (chunked / συμπιεσμένη απάντηση), το xbmcvfs επιστρέφει κενό ενώ η σύνδεση είναι εντάξει.
    """
    temp = 'special://temp/gkobu_repocheck_%s.tmp' % tag
    start = time.time()
    readable = False
    try:
        if xbmcvfs.copy(url, temp):
            f = xbmcvfs.File(temp)
            try:
                readable = len(f.readBytes(1)) > 0
            finally:
                f.close()
    except Exception as e:
        log('%s: %r' % (url, e))
    seconds = time.time() - start
    try:
        xbmcvfs.delete(temp)
    except Exception:
        pass
    return readable, seconds


def explain(url):
    """(ετικέτα, λεπτομέρεια) για το γιατί δεν διαβάστηκε. Με requests, όπως φαίνεται από τη Python."""
    agent = getattr(xbmc, 'getUserAgent', lambda: 'Kodi')()
    try:
        resp = requests.get(url, headers={'User-Agent': agent}, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT), stream=True)
        resp.close()
    except requests.exceptions.Timeout:
        return 'ΝΕΚΡΟ (δεν απάντησε)', url
    except requests.exceptions.RequestException as e:
        return 'ΝΕΚΡΟ (%s)' % type(e).__name__, '%s\n   %s' % (url, str(e)[:200])
    if resp.status_code >= 400:
        return 'ΣΦΑΛΜΑ %d' % resp.status_code, url
    return 'ΔΕΝ ΤΟ ΔΙΑΒΑΖΕΙ ΤΟ KODI (το Python το φτάνει)', url


def check_one(addonid, name, folder=''):
    url, old_schema = repo_url(addonid, folder)
    suffix = ' / παλιό σχήμα' if old_schema else ''
    if url is None:
        return dict(id=addonid, name=name, ok=False, tag='ΛΑΝΘΑΣΜΕΝΗ ΡΥΘΜΙΣΗ' + suffix,
                     detail='χωρίς directory στο addon.xml')
    readable, seconds = kodi_reads(url, addonid)
    if not readable:
        tag, detail = explain(url)
        return dict(id=addonid, name=name, ok=False, tag=tag + suffix, detail=detail, seconds=seconds)
    if seconds > FAST:
        # λειτουργεί, απλώς αργεί: δεν είναι πρόβλημα, μπαίνει σε δικό του τμήμα της αναφοράς
        return dict(id=addonid, name=name, ok=True, slow=True, tag=('ΑΡΓΟ (%.0fs)' % seconds) + suffix, detail=url, seconds=seconds)
    return dict(id=addonid, name=name, ok=True, tag=('OK (%.1fs)' % seconds) + suffix, detail=url, seconds=seconds)


def name_list(names):
    found = sorted(names)
    text = ', '.join(found[:3])
    if len(found) > 3:
        text += ' και άλλα %d' % (len(found) - 3)
    return text


def show_report(results):
    problems = [r for r in results if not r['ok']]
    slow = [r for r in results if r['ok'] and r.get('slow')]
    fine = [r for r in results if r['ok'] and not r.get('slow')]
    lines = []
    if problems:
        lines += ['=== Προβληματικά (%d) ===' % len(problems), '']
        for r in sorted(problems, key=lambda r: r['name'].lower()):
            lines.append('%s — %s' % (r['name'], r['tag']))
            lines.append('   %s' % r.get('detail', ''))
    if slow:
        lines += ['', '=== Αργά (%d) ===' % len(slow), ''] if lines else ['=== Αργά (%d) ===' % len(slow), '']
        for r in sorted(slow, key=lambda r: -(r.get('seconds') or 0)):
            lines.append('%s — %s' % (r['name'], r['tag']))
            lines.append('   %s' % r.get('detail', ''))
    if fine:
        lines += ['', '=== OK (%d) ===' % len(fine), '']
        lines += ['%s — %s' % (r['name'], r['tag']) for r in sorted(fine, key=lambda r: r['name'].lower())]
    xbmcgui.Dialog().textviewer('Αναφορά repositories', '\n'.join(lines))


def _check():
    repos = installed_repos()
    total = len(repos)
    if not total:
        ui.finish('Δεν βρέθηκαν[CR]ενεργά repositories')
        return
    ui.show('Έλεγχος repositories[CR]%d εγκατεστημένα' % total, step='Repository 0 από %d' % total)
    ui.bar(0)
    results = []
    done = 0
    with ThreadPoolExecutor(max_workers=min(WORKERS, total)) as pool:
        futures = {pool.submit(check_one, addonid, name, folder): (addonid, name) for addonid, name, folder in repos}
        for future in as_completed(futures):
            done += 1
            try:
                results.append(future.result())
            except Exception as e:
                addonid, name = futures[future]
                log('%s: %r' % (addonid, e))
                results.append(dict(id=addonid, name=name, ok=False, tag='ΣΦΑΛΜΑ ΕΛΕΓΧΟΥ', detail=str(e)))
            ui.show(step='Repository %d από %d' % (done, total))
            ui.bar(done * 100 // total)
    problems = [r for r in results if not r['ok']]
    slow = [r for r in results if r['ok'] and r.get('slow')]
    if not problems and not slow:
        ui.finish('Όλα τα repositories[CR]αποκρίνονται κανονικά (%d)' % total)
        return
    if problems:
        message = 'Προβλήματα σε %d από %d:[CR]%s' % (len(problems), total, name_list(r['name'] for r in problems))
        if slow:
            message += '[CR]Αργά: %d' % len(slow)
    else:
        message = 'Αποκρίνονται όλα (%d)[CR]Αργά: %s' % (total, name_list(r['name'] for r in slow))
    ui.finish(message, 5)
    show_report(results)


def check():
    if not busy.wait_free('build', 'addons', 'repos'):
        return
    busy.acquire('repos')
    try:
        _check()
    finally:
        ui.close()
        busy.release('repos')


if __name__ == '__main__':
    check()
