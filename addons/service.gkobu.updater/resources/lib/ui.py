# -*- coding: utf-8 -*-
"""
Ένα και μοναδικό, μη-modal παράθυρο προόδου.
Μένει ανοιχτό και αλλάζει περιεχόμενο, χωρίς να καθυστερεί το script.

ΠΡΟΣΟΧΗ: όχι getControl() σε αυτό το παράθυρο. Ένα ReloadSkin διαγράφει τα στοιχεία του,
ενώ η Python κρατάει τον παλιό δείκτη, και το Kodi κρασάρει. Όλα περνούν με setProperty.
"""
import os
import re
import textwrap
import threading

import xbmc
import xbmcaddon
import xbmcgui

_addon = xbmcaddon.Addon('service.gkobu.updater')
PATH = _addon.getAddonInfo('path')
TITLE = _addon.getAddonInfo('name')
ICON = os.path.join(PATH, 'icon.png')
ERROR_ICON = os.path.join(PATH, 'resources', 'skins', 'DefaultSkin', 'media', 'Icons', 'defaulticonerror.png')
XML = 'GKoBuProgress.xml'
MIN_LINES = 2          # ύψος του πλαισίου για λίγο κείμενο
MAX_LINES = 6          # ό,τι περισσεύει μένει στο autoscroll
CHARS_PER_LINE = 22    # εκτίμηση χαρακτήρων ανά γραμμή (το κείμενο έχει πλάτος 360 px, έντονα γράμματα)
ACTIVE = 'Window.IsActive(%s)' % XML

_lock = threading.RLock()
_monitor = xbmc.Monitor()
_window = None
_state = {'message': '', 'step': '', 'icon': ICON, 'percent': None, 'working': ''}


class _ProgressWindow(xbmcgui.WindowXMLDialog):
    seen = False  # εμφανίστηκε στην οθόνη

    def onInit(self):
        self.seen = self.seen or bool(xbmc.getCondVisibility(ACTIVE))


def _lost(window):
    """True αν το παράθυρο εμφανίστηκε και μετά χάθηκε (π.χ. από reload του skin)."""
    if xbmc.getCondVisibility(ACTIVE):
        window.seen = True
        return False
    return window.seen


def lines(text):
    """
    Πόσες γραμμές θα πιάσει το μήνυμα (ανάμεσα MIN_LINES και MAX_LINES). Το skin δεν μπορεί να το μετρήσει,
    οπότε το υπολογίζουμε εδώ και μεγαλώνει το πλαίσιο ανάλογα (ιδιότητα lines). Η εκτίμηση γέρνει προς το μεγαλύτερο.
    """
    total = 0
    for part in re.split(r'\[CR\]', text or '', flags=re.I):
        part = re.sub(r'\[/?[A-Za-z]+(?:[ =][^\]]*)?\]', '', part)
        total += max(1, len(textwrap.wrap(part, CHARS_PER_LINE) or ['']))
    return max(MIN_LINES, min(MAX_LINES, total))


def _render():
    global _window
    is_new = _window is None or _lost(_window)
    if is_new:
        _window = _ProgressWindow(XML, PATH, 'DefaultSkin')
    percent = _state['percent']
    _window.setProperty('title', TITLE)
    _window.setProperty('message', _state['message'])
    _window.setProperty('step', _state['step'])
    _window.setProperty('icon', _state['icon'])
    _window.setProperty('percent', '' if percent is None else '%d%%' % percent)
    _window.setProperty('percentvalue', '' if percent is None else '%d' % percent)
    _window.setProperty('working', _state['working'])
    _window.setProperty('lines', str(lines(_state['message'])))
    if is_new:
        _window.show()


def plain(name):
    """
    Ονόματα προσθέτων/repositories έρχονται συχνά με ετικέτες του Kodi ([COLOR ..], [B], [CR]...), άλλοτε και
    ασύμβατες μεταξύ τους. Μέσα στα δικά μας μηνύματα χαλάνε τη μορφοποίηση (π.χ. μένει ένα [/B] στο τέλος).
    """
    name = re.sub(r'\[CR\]', ' ', name or '', flags=re.I)
    name = re.sub(r'\[/?(?:COLOR|B|I|UPPERCASE|LOWERCASE|CAPITALIZE|LIGHT)(?:[ =][^\]]*)?\]', '', name, flags=re.I)
    return ' '.join(name.split())


def show(message=None, step=None, icon=None):
    """Αλλάζει το κείμενο του παραθύρου (το ανοίγει αν χρειάζεται)."""
    with _lock:
        if message is not None:
            error = 'ERROR' in message
            _state['message'] = '[COLOR %s][B]%s[/B][/COLOR]' % ('red' if error else 'darkorange', message)
            _state['icon'] = ERROR_ICON if error else (icon or ICON)
        elif icon:
            _state['icon'] = icon
        if step is not None:
            _state['step'] = step
        _render()


def bar(percent):
    """0-100, ή None για να κρυφτεί η μπάρα."""
    with _lock:
        _state['percent'] = None if percent is None else max(0, min(100, int(percent)))
        _state['working'] = ''
        _render()


def working():
    """Κινούμενη μπάρα, για δουλειά χωρίς γνωστό ποσοστό. Τη σβήνει το bar() ή το finish()."""
    with _lock:
        _state.update(percent=None, working='1')
        _render()


def hold(seconds=2):
    """Αφήνει ένα σημαντικό μήνυμα να διαβαστεί. False αν κλείνει το Kodi."""
    return not _monitor.waitForAbort(seconds)


def close():
    global _window
    with _lock:
        if _window is not None:
            try:
                _window.close()
            except Exception:
                pass
            _window = None
        _state.update(message='', step='', icon=ICON, percent=None, working='')


def finish(message, seconds=2, icon=None):
    show(message, step='', icon=icon)
    bar(None)
    hold(seconds)
    close()


def reload_skin():
    # το ReloadSkin καταστρέφει τα παράθυρα: κλείνουμε πρώτα, ανοίγει ξανά στο επόμενο μήνυμα
    close()
    xbmc.executebuiltin('ReloadSkin()')
    hold(1.5)


class Bar(object):
    """Ίδια μέθοδοι με το xbmcgui.DialogProgressBG, αλλά πάνω στο δικό μας παράθυρο."""

    def create(self, heading, message=''):
        show(message)
        bar(0)

    def update(self, percent=0, heading=None, message=None):
        if message:
            show(message)
        bar(percent)

    def close(self):
        bar(None)
