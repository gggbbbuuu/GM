# -*- coding: utf-8 -*-
"""
Έλεγχος και παρακολούθηση των ενημερώσεων προσθέτων,
χωρίς άνοιγμα παραθύρου του Kodi και χωρίς να πειράζεται η πλοήγηση του χρήστη.

Τρέχει με RunScript (το καλεί και το απομακρυσμένο runner.py).
"""
import glob
import json
import os
import pathlib
import re
import sqlite3
import sys
import time

import xbmc
import xbmcvfs

# με RunScript ο φάκελος του addon δεν είναι στο sys.path
ADDON_PATH = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ADDON_PATH not in sys.path:
    sys.path.insert(0, ADDON_PATH)

from resources.lib import busy, ui

POLL = 0.5           # οι εγκαταστάσεις διαρκούν συχνά λιγότερο από ένα δευτερόλεπτο
RESCAN = 15          # κάθε πόσα ξαναζητείται ολόκληρη η λίστα (ακριβή κλήση, γεμίζει το log)
FIRST_SCAN = 5       # η πρώτη επανεξέταση νωρίτερα: έτσι φαίνεται γρήγορα μια ενημέρωση που απέτυχε
FAILED_GRACE = 3     # τόση ώρα περιμένουμε την καινούργια έκδοση, αφού το πρόσθετο φύγει από τη λίστα
STALL_TIMEOUT = 60   # καμία ενημέρωση δεν ολοκληρώθηκε τόση ώρα
TOTAL_TIMEOUT = 300
COUNT_TIMEOUT = 120  # μέγιστη αναμονή μέχρι να πάρει τιμή ο μετρητής

monitor = xbmc.Monitor()
names = {}  # addonid -> όνομα (όσο ενημερώνεται ένα πρόσθετο μπορεί να μην απαντά)
reasons = {}  # addonid -> λόγος αποτυχίας, όπως τον γράφει το Kodi στο log
_log = {'pos': None}
icons = {}  # addonid -> εικονίδιο


def log(text):
    xbmc.log('[service.gkobu.updater] addon updates: %s' % text, xbmc.LOGINFO)


LOG_ERROR = re.compile(r'(?i)\berror\b[^:\n]*: CAddonInstallJob\[([^\]\n]+)\]: (.+?)\s*$')
DEPENDENCY = re.compile(r'The dependency on (\S+) version (\S+) could not be satisfied')


def log_file():
    return xbmcvfs.translatePath('special://logpath/kodi.log')


def start_log():
    """Από εδώ και πέρα διαβάζονται οι νέες γραμμές του log."""
    try:
        _log['pos'] = os.path.getsize(log_file())
    except OSError:
        _log['pos'] = None


def new_failures():
    """
    Το Kodi γράφει στο log γιατί απέτυχε μια εγκατάσταση (π.χ. εξάρτηση που δεν ικανοποιείται), ενώ το πρόσθετο
    μένει στη λίστα των εκκρεμών. Εδώ μαζεύονται οι νέες τέτοιες γραμμές στο reasons.
    """
    if _log['pos'] is None:
        return
    try:
        path = log_file()
        size = os.path.getsize(path)
        if size < _log['pos']:
            _log['pos'] = 0      # το log ξεκίνησε από την αρχή
        if size == _log['pos']:
            return
        with open(path, 'rb') as f:
            f.seek(_log['pos'])
            chunk = f.read(size - _log['pos'])
        # μόνο ολόκληρες γραμμές
        end = chunk.rfind(b'\n') + 1
        _log['pos'] += end
        for line in chunk[:end].decode('utf-8', 'replace').splitlines():
            found = LOG_ERROR.search(line)
            if found:
                reasons[found.group(1)] = found.group(2)
    except Exception as e:
        log('cannot read the log: %r' % e)
        _log['pos'] = None


def reason_text(addon_id):
    reason = reasons.get(addon_id, '')
    found = DEPENDENCY.search(reason)
    if found:
        return 'Δεν ικανοποιείται η εξάρτηση[CR]%s %s' % found.groups()
    return reason[:80]


def pending():
    """
    IDs των προσθέτων με διαθέσιμη ενημέρωση (η λίστα του addons://outdated/).
    Η κλήση ανανεώνει και το System.AddonUpdateCount.
    """
    return set(xbmcvfs.listdir('addons://outdated/')[1])


def installed_versions():
    """{addonid: έκδοση} όλων των εγκατεστημένων προσθέτων."""
    request = {'jsonrpc': '2.0', 'id': 1, 'method': 'Addons.GetAddons', 'params': {'properties': ['version', 'name', 'thumbnail']}}
    try:
        addons = json.loads(xbmc.executeJSONRPC(json.dumps(request)))['result']['addons']
    except Exception as e:
        log('cannot list the installed add-ons: %r' % e)
        return {}
    names.update((a['addonid'], ui.plain(a.get('name')) or a['addonid']) for a in addons)
    icons.update((a['addonid'], a['thumbnail']) for a in addons if a.get('thumbnail'))
    return dict((a['addonid'], a['version']) for a in addons)


def changed_since(before):
    now = installed_versions()
    return set(addon_id for addon_id, version in before.items() if now.get(addon_id, version) != version)


def addon_name(addon_id):
    return names.get(addon_id, addon_id)


def single_icon(addon_ids):
    """Το εικονίδιο του προσθέτου, όταν το μήνυμα αφορά μόνο ένα. Αλλιώς της υπηρεσίας."""
    return icons.get(min(addon_ids)) if len(addon_ids) == 1 else None


def name_list(addon_ids):
    found = sorted(addon_name(addon_id) for addon_id in addon_ids)
    text = ', '.join(found[:3])
    if len(found) > 3:
        text += ' και άλλα %d' % (len(found) - 3)
    return text


def blocked_addons():
    """Πρόσθετα με κλειστή αυτόματη ενημέρωση ή καρφιτσωμένη έκδοση: το Kodi δεν τα ενημερώνει μόνο του."""
    try:
        folder = xbmcvfs.translatePath('special://home/userdata/Database/')
        dbs = glob.glob(os.path.join(folder, 'Addons*.db'))
        db = max(dbs, key=lambda p: int(re.findall(r'\d+', os.path.basename(p))[-1]))
        con = sqlite3.connect(pathlib.Path(db).as_uri() + '?mode=ro', uri=True, timeout=5)
        try:
            return set(row[0] for row in con.execute('SELECT addonID FROM update_rules'))
        finally:
            con.close()
    except Exception as e:
        log('cannot read the update rules: %r' % e)
        return set()


def update_count():
    """
    (πλήθος, μόλις υπολογίστηκε) από το System.AddonUpdateCount.
    Μετά την εκκίνηση του Kodi είναι κενό μέχρι να τελειώσει ο πρώτος έλεγχος των repositories.
    (None, False) αν κλείνει το Kodi.
    """
    waited = False
    for _ in range(int(COUNT_TIMEOUT / POLL)):
        count = xbmc.getInfoLabel('System.AddonUpdateCount')
        if count.isdigit():
            return int(count), waited
        waited = True
        if monitor.waitForAbort(POLL):
            return None, False
    log('the update counter stayed empty')
    return 0, False


def show_updated(updated):
    ui.finish('Ενημερώθηκαν (%d):[CR]%s' % (len(updated), name_list(updated)), 4, icon=single_icon(updated))


def show_failed(failed):
    log('update failed: %s' % ', '.join('%s (%s)' % (a, reasons.get(a, 'no reason in the log')) for a in sorted(failed)))
    if len(failed) == 1:
        addon_id = next(iter(failed))
        detail = reason_text(addon_id)
        text = '%s[CR]%s' % (addon_name(addon_id), detail) if detail else addon_name(addon_id)
    else:
        text = name_list(failed)
    ui.finish('ERROR: Αποτυχία ενημέρωσης (%d):[CR]%s' % (len(failed), text), 6)


def watch_installs(first, updated, blocked, before, failed):
    """
    first: όσα εκκρεμούν, updated: όσα έχουν ήδη ενημερωθεί, failed: εδώ μπαίνουν όσα απέτυχαν.
    Ένα πρόσθετο ενημερώθηκε μόνο όταν άλλαξε η εγκατεστημένη έκδοση. Αν φύγει από τη λίστα των
    εκκρεμών χωρίς να αλλάξει (π.χ. ο φάκελός του είναι κλειδωμένος στα Windows), η ενημέρωση απέτυχε.
    False αν διακόπηκε (κλείσιμο Kodi ή αναπαραγωγή).
    """
    remaining = set(first)
    finished = set(updated)
    vanished = {}  # addonid -> πότε είδαμε ότι έφυγε από τη λίστα
    start = last_change = time.time()
    last_scan = start - (RESCAN - FIRST_SCAN)
    while remaining:
        total = len(remaining) + len(finished)
        # το Kodi εγκαθιστά ένα-ένα, με αλφαβητική σειρά ID
        current_id = min(remaining)
        ui.show('Ενημερώνεται[CR]%s' % addon_name(current_id),
                step='Πρόσθετο %d από %d' % (len(finished) + 1, total),
                icon=icons.get(current_id))
        ui.bar(len(finished) * 100 // total)
        if monitor.waitForAbort(POLL):
            return False
        if xbmc.getCondVisibility('Player.HasMedia'):
            log('playback started, updates continue in the background')
            return False
        newly = changed_since(before) & remaining
        new_failures()
        for addon_id in list(remaining):
            if addon_id in reasons and addon_id not in newly:
                remaining.discard(addon_id)   # ο installer του Kodi απέτυχε: δεν υπάρχει λόγος να περιμένουμε
                vanished.pop(addon_id, None)
                failed.add(addon_id)
                last_change = time.time()
        if not remaining:
            break
        if time.time() - last_scan >= RESCAN:
            last_scan = time.time()
            current = pending()
            for addon_id in remaining - current - newly:
                vanished.setdefault(addon_id, time.time())
            for addon_id in current:
                vanished.pop(addon_id, None)  # ξαναεμφανίστηκε: το Kodi ξαναδοκιμάζει
            remaining |= current - finished - blocked - failed
        for addon_id, since in list(vanished.items()):
            if addon_id in newly:
                del vanished[addon_id]
            elif time.time() - since >= FAILED_GRACE:
                del vanished[addon_id]
                remaining.discard(addon_id)
                failed.add(addon_id)
                last_change = time.time()
        if newly:
            remaining -= newly
            finished |= newly
            last_change = time.time()
        elif time.time() - last_change >= STALL_TIMEOUT or time.time() - start >= TOTAL_TIMEOUT:
            log('still pending: %s' % ', '.join(sorted(remaining)))
            ui.finish('Εκκρεμούν %d ενημερώσεις:[CR]%s' % (len(remaining), name_list(remaining)), 4,
                      icon=single_icon(remaining))
            return True
    if finished:
        ui.bar(100)
        show_updated(finished)
    return True


def updateprogress():
    # η σημαία κρατάει τη νέα υπηρεσία σε αναμονή, αν ενημερωθεί η ίδια όσο τρέχουμε
    busy.acquire('addons')
    try:
        # οι εκδόσεις πριν τον έλεγχο: έτσι μετράει και ό,τι εγκατασταθεί πριν το δούμε στη λίστα
        before = installed_versions()
        reasons.clear()
        start_log()
        # το Kodi ελέγχει τα repositories στο παρασκήνιο
        xbmc.executebuiltin('UpdateAddonRepos()')
        # το παράθυρο μένει ανοιχτό για όλη τη διάρκεια του ελέγχου
        ui.show('Έλεγχος για[CR]ενημερώσεις προσθέτων')
        ui.working()
        if not ui.hold(2):
            return
        count, just_computed = update_count()
        if count is None:
            return
        # η λίστα ζητείται μόνο αν ο μετρητής δείχνει ότι υπάρχει κάτι
        found = pending() if count else set()
        updated = changed_since(before)
        if not found and not updated:
            if count and just_computed:
                ui.finish('Ενημερώθηκαν %d πρόσθετα' % count)
            else:
                ui.finish('Δεν υπάρχουν[CR]ενημερώσεις προσθέτων')
            return
        blocked = (found - updated) & blocked_addons() if found else set()
        remaining = found - blocked - updated
        failed = set()
        if remaining:
            if not watch_installs(remaining, updated, blocked, before, failed):
                return
        elif updated:
            show_updated(updated)
        if failed:
            show_failed(failed)
        if blocked:
            log('updates waiting for manual install: %s' % ', '.join(sorted(blocked)))
            ui.bar(None)
            ui.finish('Χειροκίνητη ενημέρωση (%d):[CR]%s' % (len(blocked), name_list(blocked)), 6,
                      icon=single_icon(blocked))
    finally:
        ui.close()
        busy.release('addons')


if __name__ == '__main__':
    updateprogress()
