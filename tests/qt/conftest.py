"""Fixtures for the Qt UI tests (pytest-qt, offscreen platform, FakeCore).

Run: ``QT_QPA_PLATFORM=offscreen python -m pytest tests/qt``. The platform is forced to
``offscreen`` here as well, so no window ever appears on screen and nothing outlives the test.

Isolation: every test runs with QSettings in INI format under its own tmp dir and with test
organization / application names (:func:`_isolated_settings`), so no test, and no code a test runs
(``QSettings()`` in the rail or the main window, ``create_application``), can read or write the real
app's settings. The palette is pinned to the built-in one (below), whatever the developer's shell exports.

Screenshots: ``shot(widget, name)`` saves ``<name>.png`` into ``$SCIGENT_QT_SHOTS`` (default: a
``scigent_qt_shots`` folder in the system temp dir) and returns the path.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")  # must precede the first Qt import
# The suite pins the BUILT-IN palette (its literal colours are what the tests assert); the app's default
# palette (theme.DEFAULT_PALETTE, champagne) is exercised by tests/qt/test_palettes.py explicitly (tests
# that need another palette set it themselves, e.g. monkeypatch.setenv). Assigned, not setdefault: a
# developer shell exporting SCIGENT_QT_PALETTE must not change what the suite asserts.
os.environ["SCIGENT_QT_PALETTE"] = "builtin"


def _system_font_dir() -> str | None:
    """The offscreen platform has no font database of its own: without this, text renders as tofu."""
    candidates = [
        os.path.join(os.environ.get("WINDIR", "C:/Windows"), "Fonts"),
        "/System/Library/Fonts",
        "/usr/share/fonts",
    ]
    return next((d for d in candidates if os.path.isdir(d)), None)


if os.environ.get("QT_QPA_PLATFORM") == "offscreen" and not os.environ.get("QT_QPA_FONTDIR"):
    _font_dir = _system_font_dir()
    if _font_dir:
        os.environ["QT_QPA_FONTDIR"] = _font_dir

import tempfile  # noqa: E402
from collections.abc import Callable, Iterator  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

import pytest  # noqa: E402

pytest.importorskip("PySide6.QtWidgets", reason="Qt UI tests need PySide6 (the `qt` extra)")
pytest.importorskip("pytestqt", reason="Qt UI tests need pytest-qt")

from PySide6.QtCore import QCoreApplication, QSettings  # noqa: E402
from PySide6.QtGui import QFont, QFontDatabase  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from scigent.platforms.qt.events import SIGNAL_SPECS, EventHub  # noqa: E402
from scigent.platforms.qt.fake_core import FakeCore  # noqa: E402
from scigent.platforms.qt.workers import wait_for_pool  # noqa: E402

#: The organization / application names every Qt test runs under (never the app's own).
TEST_ORG_NAME = "ScigentQtTests"
TEST_APP_NAME = "ScigentQtTestApp"
_SETTINGS_SCOPES = (QSettings.Scope.UserScope, QSettings.Scope.SystemScope)

SHOTS_DIR = Path(os.environ.get("SCIGENT_QT_SHOTS") or Path(tempfile.gettempdir()) / "scigent_qt_shots")


class HubRecorder:
    """Records every EventHub signal emission as ``(name, args)`` in GUI-thread delivery order."""

    def __init__(self, hub: EventHub) -> None:
        self.events: list[tuple[str, tuple[Any, ...]]] = []
        for name in SIGNAL_SPECS:
            getattr(hub, name).connect(self._make_slot(name))

    def _make_slot(self, name: str) -> Callable[..., None]:
        def slot(*args: Any) -> None:
            self.events.append((name, args))

        return slot

    def named(self, name: str) -> list[tuple[Any, ...]]:
        return [args for n, args in self.events if n == name]

    def names(self) -> list[str]:
        return [n for n, _ in self.events]

    def clear(self) -> None:
        self.events.clear()

    def turn_states(self, session_id: str) -> list[str]:
        return [args[0].state for args in self.named("turnStateChanged") if args[0].session_id == session_id]


@pytest.fixture(scope="session", autouse=True)
def _offscreen_ui_font(qapp: QApplication) -> None:
    """Offscreen picks an arbitrary first font family; pin a normal UI face so screenshots are legible."""
    if QApplication.platformName() != "offscreen":
        return
    families = set(QFontDatabase.families())
    for family in ("Segoe UI", "Helvetica Neue", "Helvetica", "DejaVu Sans", "Arial"):
        if family in families:
            qapp.setFont(QFont(family, 10))
            return


def _point_settings_at(root: Path) -> None:
    """``QSettings()`` (and any INI-format QSettings by name) resolves under ``root``, with test names."""
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    for scope in _SETTINGS_SCOPES:
        QSettings.setPath(QSettings.Format.IniFormat, scope, str(root / scope.name))
    QCoreApplication.setOrganizationName(TEST_ORG_NAME)
    QCoreApplication.setOrganizationDomain("")
    QCoreApplication.setApplicationName(TEST_APP_NAME)


@pytest.fixture(scope="session", autouse=True)
def _isolated_settings_store(qapp: QApplication, tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Session-wide: settings go to a tmp INI store (also for session/module-scoped fixtures); the
    process's names and default format are put back at the end."""
    saved = (
        QSettings.defaultFormat(),
        QCoreApplication.organizationName(),
        QCoreApplication.organizationDomain(),
        QCoreApplication.applicationName(),
    )
    _point_settings_at(tmp_path_factory.mktemp("qsettings"))
    yield
    QSettings.setDefaultFormat(saved[0])
    QCoreApplication.setOrganizationName(saved[1])
    QCoreApplication.setOrganizationDomain(saved[2])
    QCoreApplication.setApplicationName(saved[3])


@pytest.fixture(autouse=True)
def _isolated_settings(_isolated_settings_store: None, tmp_path: Path) -> None:
    """Per test: a fresh, empty settings store under the test's tmp dir, and the test names again (a
    test that ran ``create_application`` set the real ones; the store stays tmp either way)."""
    _point_settings_at(tmp_path / "qsettings")


@pytest.fixture
def hub(qapp: QApplication) -> Iterator[EventHub]:
    h = EventHub()
    yield h
    h.deleteLater()


@pytest.fixture
def recorder(hub: EventHub) -> HubRecorder:
    return HubRecorder(hub)


@pytest.fixture
def fake_core_factory(hub: EventHub) -> Iterator[Callable[..., FakeCore]]:
    """``make(delay_scale=0.0, start=True)`` → a FakeCore bound to ``hub``; all are shut down after the test."""
    made: list[FakeCore] = []

    def make(*, delay_scale: float = 0.0, start: bool = True, seed: bool = True) -> FakeCore:
        core = FakeCore(delay_scale=delay_scale, seed=seed, start_delay_s=0.0)
        made.append(core)
        if start:
            core.start(hub)
        return core

    yield make
    for core in made:
        core.shutdown()
        core.wait_quiet(5.0)
    wait_for_pool(5000)


@pytest.fixture
def fake_core(fake_core_factory: Callable[..., FakeCore]) -> FakeCore:
    """A started, seeded FakeCore with zero pacing (scripts run as fast as possible, still threaded)."""
    return fake_core_factory()


@pytest.fixture
def shot() -> Callable[[QWidget, str], Path]:
    def _shot(widget: QWidget, name: str) -> Path:
        SHOTS_DIR.mkdir(parents=True, exist_ok=True)
        path = SHOTS_DIR / f"{name}.png"
        QApplication.processEvents()
        assert widget.grab().save(str(path)), f"could not save screenshot {path}"
        return path

    return _shot


@pytest.fixture(autouse=True)
def _close_all_windows(qapp: QApplication) -> Iterator[None]:
    """Belt and braces: no top-level widget survives a test."""
    yield
    for widget in QApplication.topLevelWidgets():
        widget.close()
        widget.deleteLater()
    QApplication.processEvents()
