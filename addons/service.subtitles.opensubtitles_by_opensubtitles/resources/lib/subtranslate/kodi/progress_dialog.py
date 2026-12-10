# -*- coding: utf-8 -*-
"""The progress window of the search and of a translation (2026-12-10, user request).

Some skins give Kodi's progress dialog too little height: the last lines are cut. With the setting
"custom_progress" the add-on draws its own window (``resources/skins/Default/1080i/subtranslate-progress.xml``),
with the methods of ``xbmcgui.DialogProgress`` (create, update, iscanceled, close), so the callers do not change:
Cancel keeps what was found, as before. Anything wrong with it: Kodi's own dialog.
"""
import logging

log = logging.getLogger("subtranslate")

XML = "subtranslate-progress.xml"
SETTING = "custom_progress"
HEADING, TEXT, BAR, CANCEL = 10, 20, 30, 40
BACK_ACTIONS = frozenset((9, 10, 92))


def _dialog_base():
    import xbmcgui

    return getattr(xbmcgui, "WindowXMLDialog", object)


def _window():
    """The window (the class is made when needed: xbmcgui is only there inside Kodi)."""
    base = _dialog_base()

    class Window(base):
        pressed = False

        def onClick(self, control_id):
            if control_id == CANCEL:
                self.pressed = True

        def onAction(self, action):
            if action.getId() in BACK_ACTIONS:  # Back cancels, like Kodi's dialog (other keys: the controls)
                self.pressed = True

    return Window


class CustomProgress(object):
    """The add-on's window, used like ``xbmcgui.DialogProgress``."""

    tall = True  # room for one line per item

    def __init__(self):
        self.window = None
        self.cancelled = False
        self.message = ""

    def create(self, heading, message=""):
        from .common import ADDON_PATH

        self.window = _window()(XML, ADDON_PATH, "Default", "1080i")
        self.window.show()
        self.window.setProperty("heading", heading)
        self.window.setProperty("cancelled", "")
        self.update(0, message)

    def update(self, percent, message=None):
        if message is not None:
            self.message = message
        if self.window is None or self.iscanceled():
            return
        try:
            if message is not None:
                self.window.getControl(TEXT).setText(message.replace("\n", "[CR]"))
            self.window.getControl(BAR).setPercent(max(0, min(100, percent)))
        except Exception as err:  # noqa: BLE001 - never the search or the translation
            log.debug("Progress window not updated: %s", err)

    def iscanceled(self):
        import xbmc

        if self.cancelled:
            return True
        window = self.window
        if window is None:
            return False
        xbmc.sleep(1)  # Kodi runs onClick / onAction of the script's windows while the script sleeps
        if window.pressed or window.getProperty("cancelled"):
            self.cancelled = True
            self.close()  # at once: the press is seen
        return self.cancelled

    def close(self):
        window, self.window = self.window, None
        if window is not None:
            window.close()


class _Choice(object):
    """``DialogProgress`` or the add-on's window, chosen at ``create`` (the setting read then)."""

    def __init__(self):
        self.dialog = None

    @property
    def tall(self):
        return getattr(self.dialog, "tall", False) is True

    def create(self, heading, message=""):
        import xbmcgui

        from .common import ADDON

        try:
            if ADDON.getSettingBool(SETTING) is True:
                self.dialog = CustomProgress()
                self.dialog.create(heading, message)
                return
        except Exception:  # noqa: BLE001 - Kodi's own dialog instead
            log.exception("Progress window of the add-on not shown")
            try:
                self.dialog.close()
            except Exception:  # noqa: BLE001
                pass
        self.dialog = xbmcgui.DialogProgress()
        self.dialog.create(heading, message)

    def update(self, percent, message=None):
        if message is None:
            self.dialog.update(percent)
        else:
            self.dialog.update(percent, message)

    def iscanceled(self):
        return self.dialog.iscanceled()

    def close(self):
        if self.dialog is not None:
            self.dialog.close()


def progress_dialog():
    return _Choice()
