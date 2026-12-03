# -*- coding: utf-8 -*-
"""Functions that can be left out of a release (0.37.0).

``scripts/build_zip.py --without context-cards`` (or ``ST_CONTEXT_CARDS=0``) writes ``False`` here in
the zip and removes the "Context Cards" tab from its settings: the add-on then behaves as before.
"""
CONTEXT_CARDS = True
# 0.40.5~beta4 (user request): anonymous usage statistics. False here (or ``ST_USAGE_STATS=0`` /
# ``--without usage-stats`` when building) leaves them out: nothing is ever sent, and the setting and the note
# of the help are not shown.
# Opensubtitles and more: off. Nothing is sent to the server of SubTranslate (user decision).
USAGE_STATS = False
# feature/lektor (prototype): the voice-over ("Voice-over" tab, More options > Voice-over: sound test).
# Opensubtitles and more: off (user decision). Nothing of it is shown, read or sent.
SPOKEN = False
