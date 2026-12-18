"""Settings tab."""

from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from core.keyboard_monitor import KeyboardDevice, enumerate_physical_keyboards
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

        self.keyboard_assoc_check = QCheckBox(
            "Require an enrolled physical keyboard to be connected while typing"
        )
        self.detected_keyboard_combo = QComboBox()
        self.refresh_keyboards_btn = QPushButton("Refresh")
        self.enroll_keyboard_btn = QPushButton("Enroll")
        self.clear_keyboards_btn = QPushButton("Clear")
        self.enrolled_keyboards_label = self._hint("No physical keyboards enrolled.")
        self._detected_devices: list[KeyboardDevice] = []
        self._enrolled_devices: list[KeyboardDevice] = []

        self.inspection_enabled_check = QCheckBox(
            "Inspect related project files during typing"
        )
        self.inspection_min_spin = QSpinBox()
        self.inspection_min_spin.setRange(20, 5000)
        self.inspection_min_spin.setSuffix(" chars")
        self.inspection_max_spin = QSpinBox()
        self.inspection_max_spin.setRange(20, 10000)
        self.inspection_max_spin.setSuffix(" chars")
        self.inspection_count_spin = QSpinBox()
        self.inspection_count_spin.setRange(1, 2)
        self.inspection_count_spin.setSuffix(" file(s)")
        self.inspection_duration_spin = QDoubleSpinBox()
        self.inspection_duration_spin.setRange(0.2, 30.0)
        self.inspection_duration_spin.setSingleStep(0.5)
        self.inspection_duration_spin.setSuffix(" s")
        self.inspection_related_check = QCheckBox(
            "Restrict inspection to related project files"
        )
        self.inspection_mouse_check = QCheckBox(
            "Move the mouse to the VS Code Explorer during inspection"
        )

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

        form.addRow("Physical keyboard:", self.keyboard_assoc_check)
        kb_row = QHBoxLayout()
        kb_row.addWidget(self.detected_keyboard_combo, 1)
        kb_row.addWidget(self.refresh_keyboards_btn)
        kb_row.addWidget(self.enroll_keyboard_btn)
        kb_row.addWidget(self.clear_keyboards_btn)
        form.addRow("Detected devices:", kb_row)
        form.addRow("", self.enrolled_keyboards_label)
        form.addRow(
            "",
            self._hint(
                "Enroll your keyboard in each connection mode (USB, 2.4 GHz, Bluetooth). "
                "Note: 2.4 GHz USB receivers may remain present in Windows even when the keyboard is powered off."
            ),
        )

        form.addRow("File inspection:", self.inspection_enabled_check)
        insp_range = QHBoxLayout()
        insp_range.addWidget(QLabel("Min:"))
        insp_range.addWidget(self.inspection_min_spin)
        insp_range.addWidget(QLabel("Max:"))
        insp_range.addWidget(self.inspection_max_spin)
        insp_range.addWidget(QLabel("Files:"))
        insp_range.addWidget(self.inspection_count_spin)
        insp_range.addWidget(QLabel("Duration:"))
        insp_range.addWidget(self.inspection_duration_spin)
        form.addRow("Inspection cycle:", insp_range)
        form.addRow("", self.inspection_related_check)
        form.addRow("", self.inspection_mouse_check)

        save = QPushButton("Save Settings")
        save.setObjectName("primary")
        reset = QPushButton("Restore Defaults")
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(reset)
        buttons.addWidget(save)

        container = QWidget()
        container_layout = QVBoxLayout(container)
        container_layout.addLayout(form)
        container_layout.addLayout(buttons)
        container_layout.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(container)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)

        layout = QVBoxLayout(self)
        layout.addWidget(scroll)

        save.clicked.connect(self._save)
        reset.clicked.connect(self._reset)
        self.ollama_refresh.clicked.connect(self._refresh_ollama_models)
        self.refresh_keyboards_btn.clicked.connect(self.refresh_keyboards)
        self.enroll_keyboard_btn.clicked.connect(self._enroll_selected_keyboard)
        self.clear_keyboards_btn.clicked.connect(self._clear_enrolled_keyboards)
        self.load(settings)
        self.refresh_keyboards()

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
        self.keyboard_assoc_check.setChecked(settings.keyboard_association_enabled)
        self._enrolled_devices = [
            KeyboardDevice.from_dict(item)
            for item in settings.enrolled_keyboards
            if isinstance(item, dict)
        ]
        self._update_enrolled_label()
        self.inspection_enabled_check.setChecked(settings.inspection_enabled)
        self.inspection_min_spin.setValue(settings.inspection_min_chars)
        self.inspection_max_spin.setValue(settings.inspection_max_chars)
        self.inspection_count_spin.setValue(settings.inspection_file_count)
        self.inspection_duration_spin.setValue(settings.inspection_duration_sec)
        self.inspection_related_check.setChecked(settings.inspection_related_only)
        self.inspection_mouse_check.setChecked(settings.inspection_mouse_navigation)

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
            keyboard_association_enabled=self.keyboard_assoc_check.isChecked(),
            enrolled_keyboards=[d.to_dict() for d in self._enrolled_devices],
            inspection_enabled=self.inspection_enabled_check.isChecked(),
            inspection_min_chars=self.inspection_min_spin.value(),
            inspection_max_chars=max(
                self.inspection_min_spin.value(), self.inspection_max_spin.value()
            ),
            inspection_file_count=self.inspection_count_spin.value(),
            inspection_duration_sec=self.inspection_duration_spin.value(),
            inspection_related_only=self.inspection_related_check.isChecked(),
            inspection_mouse_navigation=self.inspection_mouse_check.isChecked(),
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
            keyboard_association_enabled=defaults.keyboard_association_enabled,
            enrolled_keyboards=defaults.enrolled_keyboards,
            inspection_enabled=defaults.inspection_enabled,
            inspection_min_chars=defaults.inspection_min_chars,
            inspection_max_chars=defaults.inspection_max_chars,
            inspection_file_count=defaults.inspection_file_count,
            inspection_duration_sec=defaults.inspection_duration_sec,
            inspection_related_only=defaults.inspection_related_only,
            inspection_mouse_navigation=defaults.inspection_mouse_navigation,
        ))

    def refresh_keyboards(self) -> None:
        try:
            devices = enumerate_physical_keyboards()
        except OSError as exc:
            self.enrolled_keyboards_label.setText(f"Device detection error: {exc}")
            return
        self._detected_devices = devices
        self.detected_keyboard_combo.clear()
        for dev in devices:
            self.detected_keyboard_combo.addItem(f"{dev.name} [{dev.mode}] — {dev.instance_id}")
        if not devices:
            self.detected_keyboard_combo.addItem("No physical keyboards detected")

    def _enroll_selected_keyboard(self) -> None:
        idx = self.detected_keyboard_combo.currentIndex()
        if idx < 0 or idx >= len(self._detected_devices):
            return
        chosen = self._detected_devices[idx]
        if all(d.instance_id.casefold() != chosen.instance_id.casefold() for d in self._enrolled_devices):
            self._enrolled_devices.append(chosen)
        self._update_enrolled_label()

    def _clear_enrolled_keyboards(self) -> None:
        self._enrolled_devices.clear()
        self._update_enrolled_label()

    def _update_enrolled_label(self) -> None:
        if not self._enrolled_devices:
            self.enrolled_keyboards_label.setText("Enrolled: none")
            return
        parts = [f"{d.name} ({d.mode})" for d in self._enrolled_devices]
        self.enrolled_keyboards_label.setText("Enrolled: " + ", ".join(parts))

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
