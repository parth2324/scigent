"""The Subagents pane paints the animated S behind its views (``delegation.backdrop``): any shown panel
may start building its frames off the GUI thread. Stop and drop them after each test so no frame lands
on a torn-down relay and no loop leaks into the next test."""

from __future__ import annotations

import pytest

from scigent.platforms.qt.shell import logo_orbit


@pytest.fixture(autouse=True)
def _fresh_orbit_frames():
    yield
    logo_orbit.clear_frame_cache()
