"""The data browser window (window menu > Stored Data): memory, editable through the memory API, and
every state-DB table, read-only. See :mod:`.window`."""

from scigent.platforms.qt.data_browser.window import DataBrowserWindow, open_data_browser

__all__ = ["DataBrowserWindow", "open_data_browser"]
