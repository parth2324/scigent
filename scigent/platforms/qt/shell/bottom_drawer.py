"""The global, on-demand bottom drawer: Usage and (minimal) Settings tabs.

App-level, not session-scoped (layout spec, 2026-12-22); hidden by default and toggled from the View
menu, ``Ctrl+J`` or the status-bar button.

* **Usage** — cost per session and the total (from the session rail's summaries), tokens per session
  and the capacity manager / rate-limit back-off state (``CoreFacade.usage_snapshot``, polled off the
  GUI thread while visible), and the live work the window tracks (running turns, running subagents).
* **Settings** — theme override (system / light / dark, live), default model / effort for NEW sessions
  (passed as ``create_session(runtime=…)``), Reset layout, links to the data and settings folders, and
  the run policy: the RAM fan-out policy (high / custom with a GB reserve / none), the maximum
  delegation depth and the context budget (presets or a custom size; shown capped by the model's
  real window, which the core also enforces). The policy is read when the core starts (:func:`policy_config_overrides`), so a
  change applies at the next launch; an explicit ``SCIGENT_FANOUT_POLICY`` / ``SCIGENT_FANOUT_RESERVE_GB``
  in the environment wins over the stored choice.

The drawer IS a ringed pane (:class:`~scigent.platforms.qt.panes.PaneFrame` on ``surface``); its tabs'
scroll areas are flattened at insertion so they sit on the card.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path

from PySide6.QtCore import QEvent, QSettings, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QPalette
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QSpinBox,
    QTabWidget,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from scigent.config import DEFAULT_CONTEXT_BUDGET_TOKENS, MIN_CONTEXT_BUDGET_TOKENS
from scigent.platforms.qt import chrome, panes
from scigent.platforms.qt.contracts import EFFORTS, MODELS, CapacitySnapshot, CoreFacade, SessionSummary, UsageSnapshot
from scigent.platforms.qt.panes import PaneFrame
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.rendering.tokens import format_tokens
from scigent.platforms.qt.shell.drawers import style_close_button
from scigent.platforms.qt.workers import run_async

THEME_KEY = "appearance/theme"
DEFAULT_MODEL_KEY = "defaults/hostModel"
DEFAULT_EFFORT_KEY = "defaults/hostEffort"
_CORE_DEFAULT = "Core default"
#: Run policy (read by the core at start-up, see :func:`policy_config_overrides`).
FANOUT_POLICY_KEY = "policy/fanoutPolicy"  # "" (core default) | "high" | "custom" | "none"
FANOUT_RESERVE_GB_KEY = "policy/fanoutReserveGb"  # float, used by "custom"
MAX_DELEGATION_DEPTH_KEY = "policy/maxDelegationDepth"  # int >= 1; 0 / unset = core default
#: Upper bound offered by the depth field (the config itself only requires >= 1).
MAX_DELEGATION_DEPTH_LIMIT = 16
#: Upper bound offered by the reserve field (GB).
MAX_RESERVE_GB = 256.0
#: Context budget (``ScigentConfig.context_budget_tokens``): int tokens; 0 / unset = core default.
CONTEXT_BUDGET_KEY = "policy/contextBudgetTokens"
CONTEXT_BUDGET_PRESETS = (200_000, 400_000, 600_000, 1_000_000)
#: The custom budget's range and step (tokens); the core caps any budget at the model's window.
CONTEXT_BUDGET_MIN = MIN_CONTEXT_BUDGET_TOKENS
CONTEXT_BUDGET_MAX = 1_000_000
CONTEXT_BUDGET_STEP = 10_000
_CUSTOM = "custom"
_FANOUT_POLICY_ENV = "SCIGENT_FANOUT_POLICY"
_FANOUT_RESERVE_ENV = "SCIGENT_FANOUT_RESERVE_GB"
_CONTEXT_BUDGET_ENV = "SCIGENT_CONTEXT_BUDGET_TOKENS"
_FANOUT_POLICIES = ("high", "custom", "none")


def default_runtime(settings: QSettings) -> dict[str, object] | None:
    """The ``create_session(runtime=…)`` mapping chosen in Settings, or None for the core's defaults."""
    out: dict[str, object] = {}
    model = settings.value(DEFAULT_MODEL_KEY, "") or ""
    effort = settings.value(DEFAULT_EFFORT_KEY, "") or ""
    if model:
        out["host_model"] = str(model)
    if effort:
        out["host_effort"] = str(effort)
    return out or None


def _stored_float(settings: QSettings, key: str) -> float | None:
    try:
        value = float(settings.value(key, "") or "")
    except (TypeError, ValueError):
        return None
    return value if 0 <= value <= MAX_RESERVE_GB else None


def _stored_depth(settings: QSettings) -> int | None:
    try:
        value = int(settings.value(MAX_DELEGATION_DEPTH_KEY, 0) or 0)
    except (TypeError, ValueError):
        return None
    return value if 1 <= value <= MAX_DELEGATION_DEPTH_LIMIT else None


def _stored_budget(settings: QSettings) -> int | None:
    try:
        value = int(settings.value(CONTEXT_BUDGET_KEY, 0) or 0)
    except (TypeError, ValueError):
        return None
    return value if CONTEXT_BUDGET_MIN <= value <= CONTEXT_BUDGET_MAX else None


def policy_config_overrides(settings: QSettings, environ: Mapping[str, str] | None = None) -> dict[str, object]:
    """The ``ScigentConfig`` fields the Settings run policy sets (empty = the core's defaults).

    ``fanout_policy`` / ``fanout_reserve_gb`` / ``context_budget_tokens`` are skipped when their
    environment variable is set (an explicit operator override wins); ``fanout_reserve_gb`` is only sent with the ``custom`` policy.
    Unreadable or out-of-range stored values are ignored rather than handed to the config validator.
    """
    env = os.environ if environ is None else environ
    out: dict[str, object] = {}
    policy = str(settings.value(FANOUT_POLICY_KEY, "") or "").strip().lower()
    if policy in _FANOUT_POLICIES and not env.get(_FANOUT_POLICY_ENV, "").strip():
        out["fanout_policy"] = policy
        reserve = _stored_float(settings, FANOUT_RESERVE_GB_KEY)
        if policy == "custom" and reserve is not None and not env.get(_FANOUT_RESERVE_ENV, "").strip():
            out["fanout_reserve_gb"] = reserve
    depth = _stored_depth(settings)
    if depth is not None:
        out["max_delegation_depth"] = depth
    budget = _stored_budget(settings)
    if budget is not None and not env.get(_CONTEXT_BUDGET_ENV, "").strip():
        out["context_budget_tokens"] = budget
    return out


def _model_window(model: str | None) -> int:
    """The real context window of ``model`` (None = the core's default model); 0 when unknown."""
    try:
        from scigent.config import ScigentConfig

        config = ScigentConfig.from_env()
        if model:
            from scigent.model.runtime_controls import context_window_tokens_for_model

            return int(context_window_tokens_for_model(model, config) or 0)
        return int(config.context_window_tokens or 0)
    except Exception:  # noqa: BLE001 - the cap hint is decoration; never break the settings tab
        return 0


def _core_default_budget() -> int:
    """The budget the core uses with no Settings choice (the field default, which reads the env)."""
    from scigent.config import ScigentConfig

    try:
        value = ScigentConfig.model_fields["context_budget_tokens"].get_default(call_default_factory=True)
        return int(value)
    except Exception:  # noqa: BLE001 - a malformed env value is the core's to report, not the tab's
        return DEFAULT_CONTEXT_BUDGET_TOKENS


def _effective_budget(chosen: int, window: int, model: str | None) -> int:
    """``chosen`` as the core will enforce it (``ScigentConfig.effective_context_budget``); capped by
    ``window`` if the config cannot be read."""
    try:
        from scigent.config import ScigentConfig

        config = ScigentConfig.from_env().model_copy(update={"context_budget_tokens": chosen})
        return int(config.effective_context_budget(model))
    except Exception:  # noqa: BLE001 - the cap hint is decoration
        return min(chosen, window)


def _session_label(s: SessionSummary) -> str:
    return s.title or "New session"


class UsagePane(QWidget):
    """Tokens and cost per session + total, live work, and the capacity manager's state.

    Session rows come from the rail's summaries (no core call). Tokens and capacity come from
    ``CoreFacade.usage_snapshot``, polled on a worker thread every :data:`POLL_MS` while the tab is
    visible; a core that returns None keeps the fallback note.
    """

    POLL_MS = 2000
    FALLBACK_NOTE = "Tokens per session, capacity and rate-limit back-off are not reported by this core."

    def __init__(
        self,
        sessions: Callable[[], list[SessionSummary]],
        live: Callable[[], tuple[int, int]],
        parent: QWidget | None = None,
        *,
        core: CoreFacade | None = None,
        status_label: Callable[[SessionSummary], str | None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("UsagePane")
        self._sessions = sessions
        self._live = live
        self._core = core
        self._status_label = status_label
        self.snapshot: UsageSnapshot | None = None
        self._polling = False
        self.total_label = QLabel(self)
        self.total_label.setObjectName("UsageTotal")
        self.live_label = QLabel(self)
        self.live_label.setObjectName("UsageLive")
        self.capacity_label = QLabel(self.FALLBACK_NOTE, self)
        self.capacity_label.setObjectName("UsageCapacity")
        self.capacity_label.setWordWrap(True)
        self.capacity_label.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        self.table = QTreeWidget(self)
        self.table.setObjectName("UsageTable")
        self.table.setRootIsDecorated(False)
        self.table.setHeaderLabels(["Session", "Status", "Tokens", "Cost"])
        self.table.setFrameShape(QTreeWidget.Shape.NoFrame)
        self.table.setUniformRowHeights(True)
        header = self.table.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        top = QHBoxLayout()
        top.setSpacing(24)
        top.addWidget(self.total_label)
        top.addWidget(self.live_label)
        top.addStretch(1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(8)
        layout.addLayout(top)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.capacity_label)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(300)
        self._timer.timeout.connect(self.refresh)
        self._poll = QTimer(self)
        self._poll.setInterval(self.POLL_MS)
        self._poll.timeout.connect(self.poll)

    def schedule_refresh(self) -> None:
        if self.isVisible() and not self._timer.isActive():
            self._timer.start()

    def _label(self, s: SessionSummary) -> str:
        if self._status_label is not None:
            return self._status_label(s) or "Idle"
        return "Archived" if s.archived else s.status.title()

    def refresh(self) -> None:
        rows = sorted(self._sessions(), key=lambda s: -(s.total_cost_usd or 0.0))
        tokens = {u.session_id: u for u in self.snapshot.sessions} if self.snapshot is not None else {}
        self.table.clear()
        total = 0.0
        total_tokens = 0
        for s in rows:
            cost = s.total_cost_usd or 0.0
            total += cost
            usage = tokens.get(s.id)
            tok = _format_tokens(usage.total_tokens) if usage is not None else "—"
            total_tokens += usage.total_tokens if usage is not None else 0
            label = self._label(s)
            item = QTreeWidgetItem([_session_label(s), label, tok, f"${cost:,.2f}"])
            for col in (2, 3):
                item.setTextAlignment(col, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            if usage is not None and usage.total_tokens:
                item.setToolTip(
                    2,
                    f"Input {usage.input_tokens:,} · output {usage.output_tokens:,} · "
                    f"cache read {usage.cache_read_tokens:,} · cache write {usage.cache_create_tokens:,}",
                )
            if label in _LABEL_STATUS:  # idle sessions stay quiet
                item.setForeground(1, theme.status_text_color(_LABEL_STATUS[label]))
            else:
                item.setForeground(1, theme.muted_color())
            item.setData(0, Qt.ItemDataRole.UserRole, s.id)
            self.table.addTopLevelItem(item)
        tokens_text = f" · {_format_tokens(total_tokens)} tokens" if self.snapshot is not None else ""
        self.total_label.setText(
            f"<b>Total</b> ${total:,.2f}{tokens_text} across {len(rows)} session{'s' if len(rows) != 1 else ''}"
        )
        turns, kids = self._live()
        self.live_label.setText(
            f"Live: {turns} running turn{'s' if turns != 1 else ''} · {kids} running subagent{'s' if kids != 1 else ''}"
        )
        self.capacity_label.setText(capacity_text(self.snapshot.capacity if self.snapshot else None, self.snapshot))

    def poll(self) -> None:
        """Fetch a usage snapshot off the GUI thread (one request in flight at a time)."""
        if self._core is None or self._polling or not self.isVisible():
            return
        method = getattr(self._core, "usage_snapshot", None)
        if method is None:
            return
        self._polling = True
        ids = [s.id for s in self._sessions()]

        def done(snapshot: UsageSnapshot | None) -> None:
            self._polling = False
            self.snapshot = snapshot
            self.refresh()

        def failed(exc: BaseException) -> None:
            self._polling = False

        run_async(method, ids, on_result=done, on_error=failed, context=self)

    def showEvent(self, event) -> None:  # noqa: ANN001
        self.refresh()
        self.poll()
        self._poll.start()
        super().showEvent(event)

    def hideEvent(self, event) -> None:  # noqa: ANN001
        self._poll.stop()
        super().hideEvent(event)


_LABEL_STATUS = {"Running": "running", "Failed": "failed"}


def _format_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1000:.0f}k"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def capacity_text(capacity: CapacitySnapshot | None, snapshot: UsageSnapshot | None) -> str:
    """One line about the capacity manager (or the fallback note when the core reports nothing)."""
    if snapshot is None:
        return UsagePane.FALLBACK_NOTE
    if capacity is None:
        return "Capacity state is not available."
    if not capacity.enabled:
        return "Capacity manager off (static limits); no rate-limit back-off tracking."
    parts = [f"Processes: {capacity.held} live"]
    if capacity.queued:
        parts.append(f"{capacity.queued} queued")
    if capacity.capacity_mb:
        parts.append(f"{capacity.in_use_mb:,.0f} / {capacity.capacity_mb:,.0f} MB budget")
    if capacity.pressure:
        parts.append(f"memory {capacity.pressure}")
    if capacity.paused:
        parts.append("admission paused")
    if capacity.backing_off:
        eff, mx = capacity.effective_children_per_fanout, capacity.max_children_per_fanout
        parts.append(f"rate-limit back-off: {eff}/{mx} children per fan-out")
    else:
        parts.append("no rate-limit back-off")
    return " · ".join(parts)


class SettingsPane(QWidget):
    """Theme override, defaults for new sessions, reset layout, folder links, run policy."""

    themeChanged = Signal(str)  # "system" | "light" | "dark"
    resetLayoutRequested = Signal()

    def __init__(self, settings: QSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SettingsPane")
        self.settings = settings

        self.theme_combo = QComboBox(self)
        self.theme_combo.setObjectName("SettingsTheme")
        for mode in theme.THEME_MODES:
            self.theme_combo.addItem(mode.title(), mode)
        current = str(settings.value(THEME_KEY, "system") or "system")
        self.theme_combo.setCurrentIndex(max(0, self.theme_combo.findData(current)))
        self.theme_combo.activated.connect(self._on_theme)

        self.model_combo = QComboBox(self)
        self.model_combo.setObjectName("SettingsDefaultModel")
        self.effort_combo = QComboBox(self)
        self.effort_combo.setObjectName("SettingsDefaultEffort")
        for combo, values, key in (
            (self.model_combo, MODELS, DEFAULT_MODEL_KEY),
            (self.effort_combo, EFFORTS, DEFAULT_EFFORT_KEY),
        ):
            combo.addItem(_CORE_DEFAULT, "")
            for v in values:
                combo.addItem(v, v)
            combo.setCurrentIndex(max(0, combo.findData(str(settings.value(key, "") or ""))))
            combo.activated.connect(lambda _i, c=combo, k=key: self._store(k, c.currentData()))

        self._build_policy_controls(settings)
        self._build_budget_controls(settings)
        self.model_combo.activated.connect(lambda _i: self._sync_budget())  # the cap follows the model

        # One button style for the whole tab: flat QToolButtons of one height and one width (the
        # widest label's), so "Reset layout" no longer stands out from the folder buttons.
        self.reset_button = self._button("SettingsResetLayout", "Reset layout", "Restore the default pane layout")
        self.reset_button.clicked.connect(self.resetLayoutRequested)
        self.data_button = self._button(
            "SettingsDataFolder", "Open data && logs folder", "Open the data and logs folder (SCIGENT_HOME)"
        )
        self.data_button.clicked.connect(lambda: self.open_folder(self.data_folder()))
        self.settings_button = self._button(
            "SettingsFolder", "Open settings folder", "Open the folder that holds the app settings"
        )
        self.settings_button.clicked.connect(lambda: self.open_folder(self.settings_folder()))
        self.buttons: tuple[QToolButton, ...] = (self.reset_button, self.data_button, self.settings_button)
        self._equalize_buttons()
        folders = QHBoxLayout()
        folders.setSpacing(8)
        folders.addWidget(self.data_button)
        folders.addWidget(self.settings_button)
        folders.addStretch(1)

        form = QFormLayout()
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(8)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)
        form.addRow("Theme", self.theme_combo)
        form.addRow("Default model (new sessions)", self.model_combo)
        form.addRow("Default effort (new sessions)", self.effort_combo)
        form.addRow("Layout", self.reset_button)
        form.addRow("Folders", folders)
        form.addRow("RAM policy", self.policy_row)
        form.addRow("Max delegation depth", self.depth_spin)
        form.addRow("Context budget", self.budget_row)
        form.addRow("", self.policy_note)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 10, 16, 10)
        layout.addLayout(form)
        layout.addStretch(1)
        self.opened: list[Path] = []  # folders asked to open (tests)

    def add_section(self, widget: QWidget) -> None:
        """Append a section below the form (the permissions UI's Access contracts), before the stretch."""
        layout = self.layout()
        layout.insertWidget(max(0, layout.count() - 1), widget, 1)

    # ------------------------------------------------------------------------------------ run policy
    def _build_policy_controls(self, settings: QSettings) -> None:
        from scigent.config import ScigentConfig
        from scigent.runtime.ram_governor import DEFAULT_RESERVE_GB, HIGH_FANOUT_RESERVE_MB

        self.policy_combo = QComboBox(self)
        self.policy_combo.setObjectName("SettingsFanoutPolicy")
        self.policy_combo.setAccessibleName("RAM policy")
        for label, value, tip in (
            (_CORE_DEFAULT, "", "No fan-out policy: the core's capacity profile decides"),
            ("High", "high", f"Run children in parallel, keeping {HIGH_FANOUT_RESERVE_MB:.0f} MB of RAM free"),
            ("Custom", "custom", "Run children in parallel, keeping the chosen amount of RAM free"),
            ("No fan-out", "none", "Run every delegation tree one child at a time, depth-first"),
        ):
            self.policy_combo.addItem(label, value)
            self.policy_combo.setItemData(self.policy_combo.count() - 1, tip, Qt.ItemDataRole.ToolTipRole)
        stored = str(settings.value(FANOUT_POLICY_KEY, "") or "").strip().lower()
        self.policy_combo.setCurrentIndex(max(0, self.policy_combo.findData(stored)))
        self.policy_combo.activated.connect(self._on_policy)

        self.reserve_spin = QDoubleSpinBox(self)
        self.reserve_spin.setObjectName("SettingsFanoutReserveGb")
        self.reserve_spin.setAccessibleName("RAM to keep free (GB)")
        self.reserve_spin.setToolTip("RAM the Custom policy keeps free for other programs")
        self.reserve_spin.setRange(0.0, MAX_RESERVE_GB)
        self.reserve_spin.setDecimals(1)
        self.reserve_spin.setSingleStep(0.5)
        self.reserve_spin.setSuffix(" GB free")
        reserve = _stored_float(settings, FANOUT_RESERVE_GB_KEY)
        self.reserve_spin.setValue(DEFAULT_RESERVE_GB if reserve is None else reserve)
        self.reserve_spin.valueChanged.connect(lambda v: self._store(FANOUT_RESERVE_GB_KEY, f"{v:g}"))
        self.policy_row = QWidget(self)
        row = QHBoxLayout(self.policy_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(theme.SHAPE.space_sm)
        row.addWidget(self.policy_combo)
        row.addWidget(self.reserve_spin)
        row.addStretch(1)

        default_depth = ScigentConfig.model_fields["max_delegation_depth"].default
        self.depth_spin = QSpinBox(self)
        self.depth_spin.setObjectName("SettingsMaxDelegationDepth")
        self.depth_spin.setAccessibleName("Maximum delegation depth")
        self.depth_spin.setToolTip("How many levels of children a session may delegate (children of children ...)")
        self.depth_spin.setRange(0, MAX_DELEGATION_DEPTH_LIMIT)  # 0 shows the special "core default" text
        self.depth_spin.setSpecialValueText(f"{_CORE_DEFAULT} ({default_depth})")
        self.depth_spin.setValue(_stored_depth(settings) or 0)
        self.depth_spin.valueChanged.connect(lambda v: self._store(MAX_DELEGATION_DEPTH_KEY, v or ""))

        self.policy_note = QLabel("Policy changes apply the next time the app starts.", self)
        self.policy_note.setObjectName("SettingsPolicyNote")
        self.policy_note.setWordWrap(True)
        self.policy_note.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        self._sync_reserve_enabled()

    # ------------------------------------------------------------------------------------ context budget
    def _build_budget_controls(self, settings: QSettings) -> None:
        default = _core_default_budget()
        self._budget_default = default
        self.budget_combo = QComboBox(self)
        self.budget_combo.setObjectName("SettingsContextBudget")
        self.budget_combo.setAccessibleName("Context budget")
        self.budget_combo.setToolTip("How much context a session may fill before it is compressed")
        self.budget_combo.addItem(f"{_CORE_DEFAULT} ({format_tokens(default)})", 0)
        for preset in CONTEXT_BUDGET_PRESETS:
            self.budget_combo.addItem(format_tokens(preset), preset)
        self.budget_combo.addItem("Custom", _CUSTOM)
        self.budget_spin = QSpinBox(self)
        self.budget_spin.setObjectName("SettingsContextBudgetCustom")
        self.budget_spin.setAccessibleName("Custom context budget (thousands of tokens)")
        self.budget_spin.setRange(CONTEXT_BUDGET_MIN // 1000, CONTEXT_BUDGET_MAX // 1000)
        self.budget_spin.setSingleStep(CONTEXT_BUDGET_STEP // 1000)
        self.budget_spin.setSuffix("k tokens")
        stored = _stored_budget(settings)
        index = self.budget_combo.findData(stored or 0)
        if stored is not None and index < 0:
            index = self.budget_combo.findData(_CUSTOM)
        self.budget_combo.setCurrentIndex(max(0, index))
        self.budget_spin.setValue(min(CONTEXT_BUDGET_MAX, stored or default) // 1000)
        self.budget_combo.activated.connect(self._on_budget)
        self.budget_spin.valueChanged.connect(self._on_budget_custom)
        self.budget_effective = QLabel(self)
        self.budget_effective.setObjectName("SettingsContextBudgetEffective")
        self.budget_effective.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        self.budget_row = QWidget(self)
        row = QHBoxLayout(self.budget_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(theme.SHAPE.space_sm)
        row.addWidget(self.budget_combo)
        row.addWidget(self.budget_spin)
        row.addWidget(self.budget_effective)
        row.addStretch(1)
        self._sync_budget()

    def context_budget(self) -> int:
        """The chosen budget in tokens (0 = core default)."""
        data = self.budget_combo.currentData()
        if data == _CUSTOM:
            return self.budget_spin.value() * 1000
        return int(data or 0)

    def _on_budget(self, _index: int) -> None:
        self._store(CONTEXT_BUDGET_KEY, self.context_budget())
        self._sync_budget()

    def _on_budget_custom(self, _value: int) -> None:
        if self.budget_combo.currentData() == _CUSTOM:
            self._store(CONTEXT_BUDGET_KEY, self.context_budget())
        self._sync_budget()

    def _sync_budget(self) -> None:
        self.budget_spin.setEnabled(self.budget_combo.currentData() == _CUSTOM)
        chosen = self.context_budget() or self._budget_default
        model = str(self.model_combo.currentData() or "") or None
        window = _model_window(model)
        if window <= 0:
            self.budget_effective.setText("")
            self.budget_effective.setToolTip("")
            return
        effective = min(_effective_budget(chosen, window, model), window)  # consistent with the shown window
        if effective < chosen:
            text = f"capped at {format_tokens(effective)}: the model window is {format_tokens(window)}"
        else:
            text = f"of a {format_tokens(window)} model window"
        self.budget_effective.setText(text)
        self.budget_effective.setToolTip("The budget never exceeds the model's real context window")

    def fanout_policy(self) -> str:
        return str(self.policy_combo.currentData() or "")

    def _on_policy(self, _index: int) -> None:
        self._store(FANOUT_POLICY_KEY, self.fanout_policy())
        if self.fanout_policy() == "custom":  # the shown reserve is what Custom will use
            self._store(FANOUT_RESERVE_GB_KEY, f"{self.reserve_spin.value():g}")
        self._sync_reserve_enabled()

    def _sync_reserve_enabled(self) -> None:
        self.reserve_spin.setEnabled(self.fanout_policy() == "custom")

    def _button(self, name: str, text: str, tip: str) -> QToolButton:
        button = QToolButton(self)
        button.setObjectName(name)
        button.setText(text)
        button.setToolTip(tip)
        button.setAccessibleName(text.replace("&&", "&"))
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        chrome.set_variant(button, "flat")
        return button

    def _equalize_buttons(self) -> None:
        """Give every settings button the same height (``theme.SHAPE.button_h``) and the widest one's width."""
        width = max(b.sizeHint().width() for b in self.buttons)
        for b in self.buttons:
            b.setFixedSize(width, max(theme.SHAPE.button_h, b.sizeHint().height()))

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange) and hasattr(self, "buttons"):
            self._equalize_buttons()

    def theme_mode(self) -> str:
        return str(self.theme_combo.currentData() or "system")

    def _on_theme(self, _index: int) -> None:
        mode = self.theme_mode()
        self._store(THEME_KEY, mode)
        self.themeChanged.emit(mode)

    def _store(self, key: str, value: object) -> None:
        self.settings.setValue(key, value or "")
        self.settings.sync()

    @staticmethod
    def data_folder() -> Path:
        """``SCIGENT_HOME`` (``logs/core.log`` lives under it), resolved by the core's config module."""
        try:
            from scigent.config import _default_scigent_home

            return Path(_default_scigent_home())
        except Exception:  # noqa: BLE001 - config import problems must not break the settings tab
            return Path(os.environ.get("SCIGENT_HOME") or Path.home())

    def settings_folder(self) -> Path:
        return Path(self.settings.fileName()).parent

    def open_folder(self, path: Path) -> None:
        self.opened.append(path)
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return  # headless runs never launch a file manager
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


class BottomDrawer(PaneFrame):
    """The bottom pane: ``QTabWidget`` with Usage + Settings and a hide button."""

    closeRequested = Signal()

    def __init__(self, usage: UsagePane, settings_pane: SettingsPane, parent: QWidget | None = None) -> None:
        super().__init__(parent, fill_role="surface", rings=True)
        self.setObjectName("BottomDrawer")
        self.usage = usage
        self.settings_pane = settings_pane
        self.tabs = QTabWidget(self)
        self.tabs.setTabBar(theme.make_accent_tab_bar(self.tabs))  # current tab: accent_fill tint
        self.tabs.setObjectName("BottomDrawerTabs")
        self.tabs.setDocumentMode(True)
        for panel in (usage, settings_pane):
            panes.flatten_scroll_areas(panel)
        self.tabs.addTab(usage, "Usage")
        self.tabs.addTab(settings_pane, "Settings")
        close = QToolButton(self.tabs)
        close.setObjectName("BottomDrawerClose")
        close.setAutoRaise(True)
        style_close_button(close)
        close.setAccessibleName("Hide bottom panel")
        close.setToolTip("Hide")
        close.clicked.connect(self.closeRequested)
        self.tabs.setCornerWidget(close, Qt.Corner.TopRightCorner)
        self.close_button = close
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.tabs)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        if event.type() == QEvent.Type.ApplicationPaletteChange and hasattr(self, "close_button"):
            style_close_button(self.close_button)  # glyph colours follow the scheme
        super().changeEvent(event)

    def tab_id(self) -> str:
        return "settings" if self.tabs.currentWidget() is self.settings_pane else "usage"

    def set_tab(self, tab_id: str) -> None:
        self.tabs.setCurrentWidget(self.settings_pane if tab_id == "settings" else self.usage)
