# -*- coding: utf-8 -*-
"""Functions that can be left out of a release (0.37.0).

``scripts/build_zip.py --without context-cards`` (or ``ST_CONTEXT_CARDS=0``) writes ``False`` here in
the zip and removes the "Context Cards" tab from its settings: the add-on then behaves as before.
"""
CONTEXT_CARDS = True
