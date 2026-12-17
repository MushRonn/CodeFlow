"""Settings tab."""

from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from core.scanner import normalize_dir_names, normalize_extensions
from ai.ollama import DEFAULT_OLLAMA_URL, OllamaClient, _local_base_url
from core.settings import MAX_WPM, MIN_WPM, Settings


def _split(text: str) -> list[str]:
    return [p for p in (part.strip() for part in text.replace("\n", ",").split(",")) if p]


class SettingsTab(QWidget):
    settings_saved = Signal(object)

    def __init__(self, settings: Settings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._settings = settings

        self.extensions_edit = QPlainTextEdit()
        self.extensions_edit.setMaximumHeight(110)
        self.excluded_edit = QPlainTextEdit()
        self.excluded_edit.setMaximumHeight(90)
        self.wpm_spin = QSpinBox()
        self.wpm_spin.setRange(MIN_WPM, MAX_WPM)
        self.wpm_spin.setSuffix(" WPM")
        self.mode_combo = QComboBox()
        self.mode_combo.addItems(["Realistic", "Balanced", "Instant"])
        self.follow_cursor_check = QCheckBox("Follow the typing cursor in VS Code")
        self.code_executable_edit = QLineEdit()
        self.code_executable_edit.setPlaceholderText("Auto-detect or enter the path to Code.exe")
        self.ollama_enabled = QCheckBox("Enable optional local Ollama analysis")
        self.ollama_url_edit = QLineEdit()
        self.ollama_model_combo = QComboBox()
        self.ollama_model_combo.setEditable(True)
        self.ollama_refresh = QPushButton("Refresh Models")
        self.ollama_status = QLabel("Ollama is optional and is not contacted automatically.")
        self.ollama_status.setObjectName("muted")

        form = QFormLayout()
        form.addRow("Supported extensions:", self.extensions_edit)
        form.addRow("", self._hint("Comma separated. Add your own, for example: .vue, .svelte"))
        form.addRow("Excluded folders:", self.excluded_edit)
        form.addRow("", self._hint("Folder names matched at any depth, ignoring case."))
        form.addRow("Typing speed:", self.wpm_spin)
        form.addRow("", self._hint(
            "Balanced mode varies around this speed; Realistic adds pauses and Instant has no intentional delay. "
            "Estimates use 5 characters per word and exclude VS Code verification and save overhead."
        ))
        form.addRow("Typing mode:", self.mode_combo)
        form.addRow("", self.follow_cursor_check)
        form.addRow("", self._hint(
            "During typing, CodeFlow uses word wrap and smooth cursor tracking. "
            "Disable this to keep your usual editor scrolling behavior."
        ))
        form.addRow("VS Code executable:", self.code_executable_edit)
        form.addRow("", self._hint(
            "Leave blank to auto-detect Code.exe. Typing requires the destination editor "
            "to be active in VS Code."
        ))
        form.addRow("Local AI:", self.ollama_enabled)
        form.addRow("Ollama URL:", self.ollama_url_edit)
        ollama_row = QHBoxLayout()
        ollama_row.addWidget(self.ollama_model_combo, 1)
        ollama_row.addWidget(self.ollama_refresh)
        form.addRow("Ollama model:", ollama_row)
        form.addRow("", self.ollama_status)

        save = QPushButton("Save Settings")
        save.setObjectName("primary")
        reset = QPushButton("Restore Defaults")
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(reset)
        buttons.addWidget(save)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addLayout(buttons)
        layout.addStretch(1)

        save.clicked.connect(self._save)
        reset.clicked.connect(self._reset)
        self.ollama_refresh.clicked.connect(self._refresh_ollama_models)
        self.load(settings)

    @staticmethod
    def _hint(text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("muted")
        label.setWordWrap(True)
        return label

    def load(self, settings: Settings) -> None:
        self._settings = settings
        self.extensions_edit.setPlainText(", ".join(settings.extensions))
        self.excluded_edit.setPlainText(", ".join(settings.excluded_dirs))
        self.wpm_spin.setValue(settings.estimate_wpm)
        self.mode_combo.setCurrentText(settings.typing_mode)
        self.follow_cursor_check.setChecked(settings.follow_typing_cursor)
        self.code_executable_edit.setText(settings.code_executable)
        self.ollama_enabled.setChecked(settings.use_ollama)
        self.ollama_url_edit.setText(settings.ollama_url)
        self.ollama_model_combo.setCurrentText(settings.ollama_model)

    def _save(self) -> None:
        extensions = sorted(normalize_extensions(_split(self.extensions_edit.toPlainText())))
        excluded = sorted(normalize_dir_names(_split(self.excluded_edit.toPlainText())))
        raw_ollama_url = self.ollama_url_edit.text().strip()
        if not raw_ollama_url and not self.ollama_enabled.isChecked():
            ollama_url = DEFAULT_OLLAMA_URL
        else:
            try:
                ollama_url = _local_base_url(raw_ollama_url)
            except ValueError as exc:
                QMessageBox.warning(self, "Invalid Ollama URL", str(exc))
                self.ollama_url_edit.setFocus()
                return
        updated = replace(
            self._settings,
            extensions=extensions,
            excluded_dirs=excluded,
            estimate_wpm=self.wpm_spin.value(),
            typing_mode=self.mode_combo.currentText(),
            follow_typing_cursor=self.follow_cursor_check.isChecked(),
            code_executable=self.code_executable_edit.text().strip(),
            use_ollama=self.ollama_enabled.isChecked(),
            ollama_url=ollama_url,
            ollama_model=self.ollama_model_combo.currentText().strip(),
        )
        self._settings = updated
        self.ollama_url_edit.setText(ollama_url)
        self.settings_saved.emit(updated)

    def _reset(self) -> None:
        defaults = Settings()
        self.load(replace(
            self._settings,
            extensions=defaults.extensions,
            excluded_dirs=defaults.excluded_dirs,
            estimate_wpm=defaults.estimate_wpm,
            typing_mode=defaults.typing_mode,
            follow_typing_cursor=defaults.follow_typing_cursor,
            code_executable=defaults.code_executable,
            use_ollama=defaults.use_ollama,
            ollama_url=defaults.ollama_url,
            ollama_model=defaults.ollama_model,
        ))

    def _refresh_ollama_models(self) -> None:
        try:
            status = OllamaClient(self.ollama_url_edit.text().strip()).status()
        except ValueError as exc:
            self.ollama_status.setText(str(exc))
            return
        self.ollama_status.setText(status.message)
        if status.models:
            current = self.ollama_model_combo.currentText()
            self.ollama_model_combo.clear()
            self.ollama_model_combo.addItems(status.models)
            if current in status.models:
                self.ollama_model_combo.setCurrentText(current)
        elif status.running:
            self.ollama_status.setText("Ollama is running, but no models are installed.")
