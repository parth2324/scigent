"""The data browser window (window menu > Stored Data) against FakeCore's sample tables and memory."""

from __future__ import annotations

import threading
from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractItemView

from scigent.platforms.qt import contracts as c
from scigent.platforms.qt.data_browser import DataBrowserWindow, open_data_browser
from scigent.platforms.qt.data_browser.models import PREVIEW_CHARS, DataPageModel, preview
from scigent.platforms.qt.fake_core import FAKE_AUDIT_ROWS, FAKE_PLANTED_SECRET, FakeCore
from scigent.platforms.qt.workers import wait_for_pool


class ThreadRecordingCore:
    """Wraps FakeCore: records every facade call and whether it ran on the GUI (main) thread."""

    def __init__(self, inner: FakeCore) -> None:
        self.inner = inner
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.on_main: list[str] = []

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self.inner, name)
        if name not in c.FACADE_METHODS:
            return attr

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, args))
            if threading.current_thread() is threading.main_thread():
                self.on_main.append(name)
            return attr(*args, **kwargs)

        return wrapper

    def named(self, name: str) -> list[tuple[Any, ...]]:
        return [args for n, args in self.calls if n == name]


@pytest.fixture
def core() -> ThreadRecordingCore:
    return ThreadRecordingCore(FakeCore(delay_scale=0, start_delay_s=0))


@pytest.fixture
def window(qtbot: Any, core: ThreadRecordingCore) -> DataBrowserWindow:
    w = DataBrowserWindow(core)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: w.nav.count() > 1, timeout=20000)  # the first call imports the browse module
    return w


def _open_memory(qtbot: Any, w: DataBrowserWindow) -> None:
    w.nav.setCurrentRow(0)
    qtbot.waitUntil(lambda: bool(w.memory), timeout=3000)


def _open_table(qtbot: Any, w: DataBrowserWindow, name: str) -> None:
    w.select_table(name)
    qtbot.waitUntil(lambda: w.page_model.page is not None and w.page_model.page.table == name, timeout=3000)


def _nav_texts(w: DataBrowserWindow) -> list[str]:
    return [w.nav.item(i).text() for i in range(w.nav.count())]


# ---------------------------------------------------------------------------------------- tables


def test_opens_with_names_only_and_nothing_else_read(qtbot: Any, core: Any) -> None:
    w = DataBrowserWindow(core)  # type: ignore[arg-type]
    qtbot.addWidget(w)
    w.show()
    assert w.stack.currentIndex() == 0 and w.nav.currentItem() is None  # empty right pane at once
    qtbot.waitUntil(lambda: w.nav.count() > 1, timeout=20000)
    wait_for_pool()
    texts = _nav_texts(w)
    assert texts == ["Memory", "provider_credentials", "sessions", "tool_audit"]  # names, no counts
    assert "messages" not in texts
    # the only read at open is the names-only table list: no page, no count, no memory
    assert [n for n, _a in core.calls] == ["list_data_tables"]
    assert w.stack.currentIndex() == 0 and not w.memory_loaded
    assert not core.on_main  # every core call ran on a worker


def test_memory_loads_only_when_first_shown_and_on_refresh(qtbot: Any, window: DataBrowserWindow, core: Any) -> None:
    assert core.named("list_memory_entries") == []
    _open_memory(qtbot, window)
    assert window.stack.currentIndex() == 1 and len(core.named("list_memory_entries")) == 1
    _open_table(qtbot, window, "sessions")
    window.nav.setCurrentRow(0)  # shown again: not re-read
    wait_for_pool()
    assert len(core.named("list_memory_entries")) == 1
    window.refresh_memory_button.click()
    qtbot.waitUntil(lambda: len(core.named("list_memory_entries")) == 2, timeout=3000)


def test_pages_lazily_200_rows_at_a_time_without_counting(qtbot: Any, window: DataBrowserWindow, core: Any) -> None:
    _open_table(qtbot, window, "tool_audit")
    page = window.page_model.page
    assert page is not None and len(page.rows) == c.DATA_PAGE_SIZE and page.has_more
    assert window.page_label.text() == "Rows 1–200"  # no total: nothing was counted
    assert not window.prev_button.isEnabled() and window.next_button.isEnabled()
    assert window.page_model.headerData(3, Qt.Orientation.Horizontal) == "summary"
    window.next_page()
    qtbot.waitUntil(lambda: window.page_model.page.offset == 200, timeout=3000)
    assert len(window.page_model.page.rows) == FAKE_AUDIT_ROWS - 200 and not window.page_model.page.has_more
    assert window.page_label.text() == f"Rows 201–{FAKE_AUDIT_ROWS}" and not window.next_button.isEnabled()
    assert window.page_model.headerData(0, Qt.Orientation.Vertical) == "201"
    window.next_page()  # no next page: no request
    window.prev_page()
    qtbot.waitUntil(lambda: window.page_model.page.offset == 0, timeout=3000)
    # one bounded request per page, never the whole table, and never a count
    reads = core.named("read_data_page")
    assert [a[0] for a in reads] == ["tool_audit"] * 3
    assert core.named("read_data_row_count") == []
    assert not core.on_main


def test_count_rows_runs_only_when_clicked(qtbot: Any, window: DataBrowserWindow, core: Any) -> None:
    _open_table(qtbot, window, "tool_audit")
    assert core.named("read_data_row_count") == [] and window.count_button.isEnabled()
    window.count_button.click()
    qtbot.waitUntil(lambda: window.row_count is not None, timeout=3000)
    assert core.named("read_data_row_count") == [("tool_audit",)]
    assert window.page_label.text() == f"Rows 1–200 of {FAKE_AUDIT_ROWS}"
    assert not window.count_button.isEnabled()  # counted already
    window.next_page()  # paging the same table keeps the count
    qtbot.waitUntil(lambda: window.page_model.page.offset == 200, timeout=3000)
    assert window.page_label.text() == f"Rows 201–{FAKE_AUDIT_ROWS} of {FAKE_AUDIT_ROWS}"
    window.search_box.setText("call 13")  # a new search forgets it
    window.apply_search()
    qtbot.waitUntil(lambda: window.page_model.page.query == "call 13", timeout=3000)
    assert window.row_count is None and window.page_label.text() == "Rows 1–11"
    window.count_button.click()
    qtbot.waitUntil(lambda: window.row_count is not None, timeout=3000)
    assert window.page_label.text() == "Rows 1–11 of 11 matching"
    _open_table(qtbot, window, "sessions")  # another table forgets it too
    assert window.row_count is None and window.page_label.text() == "Rows 1–3"
    assert not core.on_main


def test_splitters_use_plain_theme_handles(window: DataBrowserWindow) -> None:
    from PySide6.QtWidgets import QSplitter

    splits = window.findChildren(QSplitter)
    assert len(splits) == 2
    for split in splits:
        assert split.property("paneGutter") is True and not split.childrenCollapsible()


def test_stale_page_answer_is_dropped(qtbot: Any, window: DataBrowserWindow) -> None:
    _open_table(qtbot, window, "tool_audit")
    window.load_page(200)
    window.select_table("sessions")  # the user moves on before the tool_audit page lands
    qtbot.waitUntil(lambda: window.page_model.page.table == "sessions", timeout=3000)
    wait_for_pool()
    qtbot.wait(20)
    assert window.page_model.page.table == "sessions"


def test_search_is_server_side_and_escaped(qtbot: Any, window: DataBrowserWindow, core: Any) -> None:
    _open_table(qtbot, window, "tool_audit")
    window.search_box.setText("100%_")
    window.apply_search()
    qtbot.waitUntil(lambda: window.page_model.page.query == "100%_", timeout=3000)
    page = window.page_model.page
    assert len(page.rows) == 1 and page.rows[0][3] == "progress 100%_done"  # not "100x done"
    assert not page.has_more and window.page_label.text() == "Rows 1–1"
    assert core.named("read_data_page")[-1] == ("tool_audit",)
    # opening another table clears the search
    _open_table(qtbot, window, "sessions")
    assert window.search_box.text() == "" and window.page_model.page.query == ""


def test_typing_searches_after_a_pause(qtbot: Any, window: DataBrowserWindow) -> None:
    _open_table(qtbot, window, "tool_audit")
    qtbot.keyClicks(window.search_box, "call 13")
    qtbot.waitUntil(lambda: window.page_model.page.query == "call 13", timeout=3000)
    assert len(window.page_model.page.rows) == 11  # call 13, call 130..139


def test_planted_secret_never_reaches_the_window(qtbot: Any, window: DataBrowserWindow) -> None:
    _open_table(qtbot, window, "tool_audit")
    model = window.page_model
    shown = [model.data(model.index(r, col)) for r in range(model.rowCount()) for col in range(model.columnCount())]
    assert not any(FAKE_PLANTED_SECRET in str(v) for v in shown)
    window.table_view.selectRow(4)
    assert "[REDACTED:anthropic_key]" in window.detail.toPlainText()
    assert FAKE_PLANTED_SECRET not in window.detail.toPlainText()
    _open_table(qtbot, window, "provider_credentials")
    window.table_view.selectRow(0)
    assert "[REDACTED:secret_column]" in window.detail.toPlainText()
    assert "plain-text-value" not in window.detail.toPlainText()


def test_detail_pane_shows_full_values_and_pretty_json(qtbot: Any, window: DataBrowserWindow) -> None:
    _open_table(qtbot, window, "sessions")
    window.table_view.selectRow(0)
    text = window.detail.toPlainText()
    assert text.startswith("id  (")
    assert '"persona": "scigent_host",\n  "tags": [' in text
    grid = window.page_model.data(window.page_model.index(0, 3))
    assert grid == "{ …"  # the grid shows one line; the detail pane the whole value


def test_grid_is_read_only(qtbot: Any, window: DataBrowserWindow) -> None:
    _open_table(qtbot, window, "tool_audit")
    model = window.page_model
    index = model.index(0, 3)
    assert not model.flags(index) & Qt.ItemFlag.ItemIsEditable
    assert model.setData(index, "changed") is False
    assert window.table_view.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers
    assert model.data(index) == "call 1"


def test_preview_helper() -> None:
    assert preview(None) == "NULL"
    assert preview("a\nb") == "a …"
    assert preview("x" * (PREVIEW_CHARS + 5)) == "x" * PREVIEW_CHARS + " …"
    assert DataPageModel().rowCount() == 0


def test_unknown_or_excluded_table_error_is_shown(qtbot: Any, window: DataBrowserWindow) -> None:
    for name in ("no_such_table", "messages"):
        window.show_message("")
        window.show_table(name)
        qtbot.waitUntil(window.message.isVisible, timeout=3000)
        assert "No table named" in window.message.text()


# ---------------------------------------------------------------------------------------- memory


def _memory_texts(w: DataBrowserWindow) -> list[str]:
    return [w.memory_list.item(i).text() for i in range(w.memory_list.count())]


def test_memory_lists_project_and_user_sections(qtbot: Any, window: DataBrowserWindow) -> None:
    _open_memory(qtbot, window)
    texts = _memory_texts(window)
    assert texts[0] == "Project memory  ·  3" and texts[4] == "User memory (USER.md)  ·  2"
    assert texts[1].startswith("Raw counts live in data/raw") and "default" in texts[1]
    assert texts[5].startswith("Prefers concise answers")
    assert not window.edit_button.isEnabled() and not window.delete_button.isEnabled()
    assert not window.pin_button.isEnabled()
    window.select_entry("user", 1)
    assert window.edit_button.isEnabled() and window.delete_button.isEnabled()
    assert not window.pin_button.isEnabled()  # USER.md preferences have no pin


def test_project_facts_show_standing_in_l5_order(qtbot: Any, window: DataBrowserWindow) -> None:
    _open_memory(qtbot, window)
    texts = _memory_texts(window)
    # pinned first, then by reinforcement; the fake's L5 holds two facts
    assert [t.split("\n")[0] for t in texts[1:4]] == [
        "Raw counts live in data/raw; never edit them in place.",
        "The HPC queue caps jobs at 48 hours.",
        "Figures use the lab's colour palette.",
    ]
    assert texts[1].split("\n")[1].startswith("Pinned  ·  reinforced 2 times  ·  in prompt  ·  ")
    assert texts[2].split("\n")[1].startswith("reinforced 1 time  ·  in prompt  ·  ")
    assert texts[3].split("\n")[1].startswith("not in prompt  ·  ")
    assert "prompt" not in texts[5] and "Pinned" not in texts[5]  # preferences carry no standing


def test_pin_and_unpin_go_through_the_facade(qtbot: Any, window: DataBrowserWindow, core: Any) -> None:
    _open_memory(qtbot, window)
    window.select_entry("project", 5)
    assert window.pin_button.isEnabled() and window.pin_button.text() == "Pin"
    window.pin_button.click()
    qtbot.waitUntil(lambda: bool(core.named("set_memory_entry_pinned")), timeout=3000)
    assert core.named("set_memory_entry_pinned") == [("project", 5, True)]
    qtbot.waitUntil(lambda: _memory_texts(window)[2].startswith("Figures use"), timeout=3000)
    assert "Pinned  ·  in prompt" in _memory_texts(window)[2]
    assert window.message.text() == "Memory entry pinned."
    window.select_entry("project", 5)
    assert window.pin_button.text() == "Unpin"
    window.pin_button.click()
    qtbot.waitUntil(lambda: len(core.named("set_memory_entry_pinned")) == 2, timeout=3000)
    assert core.named("set_memory_entry_pinned")[1] == ("project", 5, False)
    qtbot.waitUntil(lambda: _memory_texts(window)[3].startswith("Figures use"), timeout=3000)
    assert window.message.text() == "Memory entry unpinned."
    assert not core.on_main


def test_pin_error_is_shown(qtbot: Any, window: DataBrowserWindow) -> None:
    window.memory = [c.MemoryEntry("project", 999, "gone")]
    window.memory_list.addItem("gone")
    window.memory_list.item(window.memory_list.count() - 1).setData(Qt.ItemDataRole.UserRole + 1, ("project", 999))
    window.select_entry("project", 999)
    window.toggle_pin()
    qtbot.waitUntil(window.message.isVisible, timeout=3000)
    assert "no longer exists" in window.message.text()


def test_edit_supersedes_through_the_memory_api(qtbot: Any, window: DataBrowserWindow, core: Any) -> None:
    _open_memory(qtbot, window)
    window.select_entry("project", 7)
    window.ask_text = lambda entry: "Raw counts are read-only."  # type: ignore[method-assign]
    window.prompt_edit()
    qtbot.waitUntil(lambda: bool(core.named("edit_memory_entry")), timeout=3000)
    assert core.named("edit_memory_entry") == [("project", 7, "Raw counts are read-only.")]
    qtbot.waitUntil(lambda: any("Raw counts are read-only." in t for t in _memory_texts(window)), timeout=3000)
    assert window.message.text() == "Memory entry updated."
    assert not core.on_main


def test_cancelled_or_unchanged_edit_calls_nothing(qtbot: Any, window: DataBrowserWindow, core: Any) -> None:
    _open_memory(qtbot, window)
    window.select_entry("user", 2)
    window.ask_text = lambda entry: None  # type: ignore[method-assign]
    window.prompt_edit()
    window.ask_text = lambda entry: entry.content  # type: ignore[method-assign]
    window.prompt_edit()
    wait_for_pool()
    assert core.named("edit_memory_entry") == []


def test_delete_retracts_through_the_memory_api(qtbot: Any, window: DataBrowserWindow, core: Any) -> None:
    _open_memory(qtbot, window)
    window.select_entry("user", 2)
    window.confirm_delete = lambda entry: False  # type: ignore[method-assign]
    window.prompt_delete()
    wait_for_pool()
    assert core.named("delete_memory_entry") == []
    window.confirm_delete = lambda entry: True  # type: ignore[method-assign]
    window.prompt_delete()
    qtbot.waitUntil(lambda: bool(core.named("delete_memory_entry")), timeout=3000)
    assert core.named("delete_memory_entry") == [("user", 2)]
    qtbot.waitUntil(lambda: _memory_texts(window)[4] == "User memory (USER.md)  ·  1", timeout=3000)


def test_memory_error_is_shown(qtbot: Any, window: DataBrowserWindow) -> None:
    entry = c.MemoryEntry("project", 999, "gone")
    window.delete_memory(entry)
    qtbot.waitUntil(window.message.isVisible, timeout=3000)
    assert "no longer exists" in window.message.text()


# ---------------------------------------------------------------------------------------- write paths


def test_no_write_path_for_other_tables() -> None:
    """The only mutating data-browser facade methods are the memory ones."""
    data_methods = {
        "list_data_tables",
        "read_data_page",
        "read_data_row_count",
        "list_memory_entries",
        "edit_memory_entry",
        "delete_memory_entry",
        "set_memory_entry_pinned",
    }
    assert data_methods <= set(c.FACADE_METHODS)
    mutating = {
        m
        for m in c.FACADE_METHODS
        if any(word in m for word in ("data", "table", "row", "cell")) and not m.startswith(("list_", "read_"))
    }
    assert mutating == set()
    window_methods = {n for n in dir(DataBrowserWindow) if any(w in n for w in ("write", "update_row", "set_cell"))}
    assert window_methods == set()


def test_window_is_non_modal_and_single(qtbot: Any, core: Any) -> None:
    first = open_data_browser(core)  # type: ignore[arg-type]  # WA_DeleteOnClose: closed below, not by qtbot
    assert not first.isModal() and first.isWindow() and first.windowTitle() == "Stored Data"
    assert open_data_browser(core) is first  # type: ignore[arg-type]
    first.close()


def test_fake_core_browse_has_no_delay() -> None:
    """The fake's browse calls are instant even at a human-watchable ``delay_scale`` (no scripted pause,
    no shared turn lock); its sample DB is built lazily on the first browse call."""
    import time

    from scigent.state import browse  # noqa: F401 - import cost is not the fake's delay

    fake = FakeCore(delay_scale=5.0, start_delay_s=0)
    assert fake._data_engine is None  # noqa: SLF001 - lazy: nothing built until the first browse call
    t0 = time.perf_counter()
    with fake._lock:  # noqa: SLF001 - a scripted turn holding the fake's lock must not block a browse
        done = threading.Event()
        threading.Thread(target=lambda: (fake.list_data_tables(), done.set()), daemon=True).start()
        assert done.wait(5)
    fake.read_data_page("tool_audit")
    fake.read_data_row_count("tool_audit")
    fake.list_memory_entries()
    fake.set_memory_entry_pinned("project", 6, True)
    assert time.perf_counter() - t0 < 2.0
    assert fake._data_engine is not None  # noqa: SLF001
