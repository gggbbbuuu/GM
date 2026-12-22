# -*- coding: utf-8 -*-
from resources.lib import ui


def progress(msg="", func="", t=1, image=None, dw='Progress.xml'):
    """
    Η υπογραφή μένει ίδια, γιατί την καλεί και το απομακρυσμένο runner.py.
    Τα func και dw δεν χρησιμοποιούνται πια.
    """
    ui.show(msg, icon=image)
    if t >= 3 and dw != 'Progress2.xml':
        ui.hold(2)  # σφάλματα και προειδοποιήσεις
