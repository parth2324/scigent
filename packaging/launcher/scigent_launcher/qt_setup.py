"""First-run / ``--setup`` credentials as a native Qt dialog (the ``qt`` shell's front end).

Same rules as the terminal prompts in ``setup.py`` (``validate`` / ``decide`` /
``SetupResult``); only the widgets differ. Imported lazily by ``qt_shell`` on the GUI thread.
"""

from __future__ import annotations

import html
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from scigent_launcher.paths import APP_NAME
from scigent_launcher.setup import SetupResult, decide, validate


class CredentialsDialog(QDialog):
    """Values never leave this process except through ``SecretStore`` (keychain / 0600 file)."""

    def __init__(self, req: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._existing: dict[str, str] = req.existing
        self.result_value: SetupResult | None = None
        self.setObjectName("CredentialsDialog")
        self.setWindowTitle(f"{APP_NAME} setup")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)  # above the splash
        self.setMinimumWidth(560)

        outer = QVBoxLayout(self)
        intro = QLabel(
            f"<b>Connect {APP_NAME} to Claude.</b><br>"
            "Enter a Claude subscription token, an Anthropic API key, or both. An OpenAI key is "
            "recommended (report synthesis, extraction and review use it).<br><br>"
            f"Create a subscription token in a terminal with:<br><code>{html.escape(req.setup_cmd)}</code><br><br>"
            f"<small>Stored in: {html.escape(req.backend)}<br>Claude Code CLI: {html.escape(req.cli_status)}</small>"
        )
        intro.setWordWrap(True)
        intro.setTextFormat(Qt.TextFormat.RichText)
        intro.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        outer.addWidget(intro)

        form = QFormLayout()
        self.token = self._secret("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat…")
        self.anthropic = self._secret("ANTHROPIC_API_KEY", "sk-ant-api…")
        self.openai = self._secret("OPENAI_API_KEY", "sk-…")
        form.addRow("Claude subscription token", self.token)
        form.addRow("Anthropic API key", self.anthropic)
        form.addRow("OpenAI API key", self.openai)
        outer.addLayout(form)

        self.use_sub = QRadioButton("If both are set: run the agent on my Claude subscription")
        self.use_api = QRadioButton("If both are set: run the agent on the Anthropic API key")
        group = QButtonGroup(self)
        group.addButton(self.use_sub)
        group.addButton(self.use_api)
        (self.use_api if req.prefer == "api" else self.use_sub).setChecked(True)
        outer.addWidget(self.use_sub)
        outer.addWidget(self.use_api)

        self.error = QLabel("")
        self.error.setWordWrap(True)
        self.error.setObjectName("setupError")
        outer.addWidget(self.error)

        buttons = QDialogButtonBox(self)
        self.save_btn = buttons.addButton("Save", QDialogButtonBox.ButtonRole.AcceptRole)
        self.skip_btn = buttons.addButton("Skip for now", QDialogButtonBox.ButtonRole.RejectRole)
        self.save_btn.setDefault(True)
        self.save_btn.clicked.connect(self._save)
        self.skip_btn.clicked.connect(self._skip)
        outer.addWidget(buttons)

    def _secret(self, key: str, placeholder: str) -> QLineEdit:
        edit = QLineEdit(self)
        edit.setObjectName(key)
        edit.setEchoMode(QLineEdit.EchoMode.Password)
        edit.setPlaceholderText("saved; leave blank to keep" if key in self._existing else placeholder)
        return edit

    def _values(self) -> tuple[str, str, str]:
        def clean(edit: QLineEdit) -> str:
            return edit.text().strip().strip('"').strip("'")

        return clean(self.token), clean(self.anthropic), clean(self.openai)

    def _save(self) -> None:
        token, anthropic, openai = self._values()
        err = validate(token, anthropic, openai)
        if not err and not (token or anthropic or self._existing):
            err = "Enter a Claude subscription token or an Anthropic API key (or choose Skip for now)."
        if err:
            self.error.setText(f"<b>{html.escape(err)}</b>")
            return
        has_both = bool(token or self._existing.get("CLAUDE_CODE_OAUTH_TOKEN")) and bool(
            anthropic or self._existing.get("ANTHROPIC_API_KEY")
        )
        prefer = ("api" if self.use_api.isChecked() else "claude_code") if has_both else None
        self.result_value = decide(token, anthropic, openai, prefer, self._existing)
        self.accept()

    def _skip(self) -> None:
        self.result_value = SetupResult(values={}, worker_backend="", skipped=True)
        self.reject()
