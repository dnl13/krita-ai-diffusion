from __future__ import annotations

import asyncio
import math
import time
import uuid
from copy import deepcopy
from pathlib import Path
from typing import cast

from krita import Krita
from PyQt5.QtCore import Qt, QTimer, QRect, QUrl, pyqtSignal
from PyQt5.QtGui import QColor, QDesktopServices, QFont, QPainter, QPalette, QPen, QFontMetrics
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QInputDialog,
)

from .. import eventloop
from ..backend.client import filter_supported_styles, resolve_arch
from ..backend.resources import Arch, ResourceId, ResourceKind, search_paths
from ..backend.server import Server
from ..files import File, FileFilter, FileFormat, FileSource
from ..image import Bounds, Extent, Image
from ..localization import translate as _
from ..model.root import root
from ..settings import ServerMode, Setting, settings
from ..style import SamplerPreset, SamplerPresets, Style, Styles, StyleSettings
from ..util import client_logger as log, sanitize_prompt
from . import theme
from .settings_widgets import (
    ComboBoxSetting,
    ExpanderButton,
    LineEditSetting,
    SettingsTab,
    SettingWidget,
    SliderSetting,
    SpinBoxSetting,
    SwitchSetting,
    TextSetting,
    WarningIcon,
)
from .switch import SwitchWidget
from .theme import SignalBlocker, add_header, icon
from .widget import create_framed_label
from ..model.connection import ConnectionState

class BatchTestSelectionDialog(QDialog):
    def __init__(self, parent: QWidget, samplers: list[str], schedulers: list[str]):
        super().__init__(parent)
        self.setWindowTitle(_("Batch Configuration"))
        self.resize(400, 500)
        
        main_layout = QVBoxLayout(self)
        columns_layout = QHBoxLayout()
        
        # Linke Spalte: Sampler
        sampler_widget = QWidget()
        sampler_vbox = QVBoxLayout(sampler_widget)
        self.sampler_boxes = []
        for sampler in samplers:
            box = QCheckBox(sampler, self)
            sampler_vbox.addWidget(box)
            self.sampler_boxes.append(box)
        sampler_vbox.addStretch()
        
        scroll_sampler = QScrollArea(self)
        scroll_sampler.setWidgetResizable(True)
        scroll_sampler.setWidget(sampler_widget)
        
        # Rechte Spalte: Scheduler
        scheduler_widget = QWidget()
        scheduler_vbox = QVBoxLayout(scheduler_widget)
        self.scheduler_boxes = []
        for scheduler in schedulers:
            box = QCheckBox(scheduler, self)
            scheduler_vbox.addWidget(box)
            self.scheduler_boxes.append(box)
        scheduler_vbox.addStretch()
        
        scroll_scheduler = QScrollArea(self)
        scroll_scheduler.setWidgetResizable(True)
        scroll_scheduler.setWidget(scheduler_widget)
        
        # Spalten in Layout einfügen
        left_col = QVBoxLayout()
        left_col.addWidget(QLabel("<b>Sampler:</b>", self))
        left_col.addWidget(scroll_sampler)
        
        right_col = QVBoxLayout()
        right_col.addWidget(QLabel("<b>Scheduler:</b>", self))
        right_col.addWidget(scroll_scheduler)
        
        columns_layout.addLayout(left_col)
        columns_layout.addLayout(right_col)
        main_layout.addLayout(columns_layout)
        
        # Buttons unten
        button_layout = QHBoxLayout()
        self.cancel_button = QPushButton(_("Cancel"), self)
        self.start_button = QPushButton(_("Start Batch"), self)
        button_layout.addWidget(self.cancel_button)
        button_layout.addWidget(self.start_button)
        main_layout.addLayout(button_layout)
        
        self.cancel_button.clicked.connect(self.reject)
        self.start_button.clicked.connect(self.accept)

    def get_selected(self) -> tuple[list[str], list[str]]:
        # Entferne '&' aus den Strings, falls vorhanden (Qt-Mnemonic Artefakt)
        selected_samplers = [box.text().replace('&', '') for box in self.sampler_boxes if box.isChecked()]
        selected_schedulers = [box.text().replace('&', '') for box in self.scheduler_boxes if box.isChecked()]
        return selected_samplers, selected_schedulers
        
class LoraItem(QWidget):
    changed = pyqtSignal()
    removed = pyqtSignal(QWidget)

    def __init__(self, loras: FileFilter, parent=None):
        super().__init__(parent)
        self.setContentsMargins(0, 0, 0, 0)

        self._loras = loras
        self._current: File | None = None
        self._is_active = True

        completer = QCompleter(self._loras)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)

        small_font = self.font()
        small_font.setPointSize(small_font.pointSize() - 1)

        grey_text = self.palette()
        grey_text.setColor(QPalette.ColorRole.Foreground, QColor(theme.grey))

        self._advanced_button = ExpanderButton(parent=self)
        self._advanced_button.toggled.connect(self._expand)

        self._select = QComboBox(self)
        self._select.setEditable(True)
        self._select.setModel(self._loras)
        self._select.setCompleter(completer)
        self._select.setMaxVisibleItems(20)
        self._select.setMinimumWidth(200)
        self._select.currentIndexChanged.connect(self._select_lora)

        expander_layout = QHBoxLayout()
        expander_layout.setContentsMargins(0, 0, 0, 0)
        expander_layout.setSpacing(0)
        expander_layout.addWidget(self._advanced_button)
        expander_layout.addWidget(self._select)

        self._warning_icon = WarningIcon(self)

        self._enabled = SwitchWidget(self)
        self._enabled.setChecked(True)
        self._enabled.toggled.connect(self._notify_changed)

        self._strength = QSpinBox(self)
        self._strength.setMinimum(-400)
        self._strength.setMaximum(400)
        self._strength.setSingleStep(5)
        self._strength.setValue(100)
        self._strength.setPrefix(_("Strength") + ": ")
        self._strength.setSuffix("%")
        self._strength.valueChanged.connect(self._notify_changed)

        self._remove = QToolButton(self)
        self._remove.setIcon(icon("discard"))
        self._remove.clicked.connect(self.remove)

        item_layout = QHBoxLayout()
        item_layout.setContentsMargins(0, 0, 0, 0)
        item_layout.addLayout(expander_layout, 3)
        item_layout.addWidget(self._enabled)
        item_layout.addWidget(self._strength, 1)
        item_layout.addWidget(self._warning_icon)
        item_layout.addWidget(self._remove)

        self._advanced = QWidget(self)
        self._advanced.setVisible(False)

        self._warning_text = QLabel(self._advanced)
        self._warning_text.setStyleSheet(f"color: {theme.yellow}; font-weight: bold;")
        self._warning_text.setVisible(False)

        trigger_label = QLabel(_("Trigger words"), parent=self._advanced)
        trigger_help = _("Optional text which is added to the prompt when the LoRA is used")
        self._trigger_edit = QLineEdit(parent=self._advanced)
        self._trigger_edit.setPlaceholderText(trigger_help)
        self._trigger_edit.textChanged.connect(self._set_triggers)

        trigger_layout = QVBoxLayout()
        trigger_layout.addWidget(trigger_label)
        trigger_layout.addWidget(self._trigger_edit)

        default_label = QLabel(_("Default Strength"), parent=self._advanced)
        default_frame, self._default_strength_value = create_framed_label("100%", self._advanced)
        self._default_strength_button = QPushButton(_("Set Default"), parent=self._advanced)
        self._default_strength_button.clicked.connect(self._set_default_strength)

        default_strength_frame_layout = QHBoxLayout()
        default_strength_frame_layout.setContentsMargins(0, 0, 0, 0)
        default_strength_frame_layout.addWidget(default_frame)
        default_strength_frame_layout.addWidget(self._default_strength_button)
        default_strength_layout = QVBoxLayout()
        default_strength_layout.addWidget(default_label)
        default_strength_layout.addLayout(default_strength_frame_layout)

        meta_layout = QHBoxLayout()
        meta_layout.addLayout(trigger_layout, 3)
        meta_layout.addLayout(default_strength_layout, 1)

        self._file_id_label = QLabel(parent=self._advanced)
        self._file_id_label.setFont(small_font)
        self._file_id_label.setPalette(grey_text)

        self._file_path_label = QLabel(parent=self._advanced)
        self._file_path_label.setFont(small_font)
        self._file_path_label.setPalette(grey_text)

        advanced_layout = QVBoxLayout()
        advanced_layout.setContentsMargins(3, 2, 0, 2)
        advanced_layout.addWidget(self._warning_text)
        advanced_layout.addLayout(meta_layout)
        advanced_layout.addWidget(self._file_id_label)
        advanced_layout.addWidget(self._file_path_label)

        line = QFrame(self)
        line.setObjectName("LeftIndent")
        line.setStyleSheet(f"#LeftIndent {{ color: {theme.line};  }}")
        line.setFrameShape(QFrame.Shape.VLine)
        line.setLineWidth(1)

        pad_layout = QHBoxLayout()
        pad_layout.setContentsMargins(7, 0, 34, 10)
        pad_layout.addWidget(line)
        pad_layout.addLayout(advanced_layout)
        self._advanced.setLayout(pad_layout)

        layout = QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(item_layout)
        layout.addWidget(self._advanced)
        self.setLayout(layout)

        if self._loras.rowCount() > 0:
            self._select_lora()

    def _expand(self):
        self._advanced.setVisible(self._advanced_button.isChecked())

    def _notify_changed(self):
        self._update()
        self.changed.emit()

    def _update(self):
        if self._current:
            self._file_id_label.setText(f"ID: {self._current.id}")
            if FileSource.local in self._current.source and self._current.path:
                path = str(self._current.path)
                if len(path) > 80:
                    path = "..." + path[-80:]
                self._file_path_label.setText(_("Local file") + f": {path}")
                self._file_path_label.setVisible(True)
            else:
                self._file_path_label.setVisible(False)
            if strength := self._current.meta("lora_strength"):
                istrength = int(strength * 100)
                self._default_strength_value.setText(f"{istrength}%")
                self._default_strength_button.setEnabled(istrength != self._strength.value())
            else:
                self._default_strength_value.setText("100%")
                self._default_strength_button.setEnabled(self._strength.value() != 100)
            self._trigger_edit.setText(self._current.meta("lora_triggers", ""))
            self._show_lora_warnings(self._current)

    def _select_lora(self):
        id = self._select.currentData()
        file = root.files.loras.find(id)
        if file and file != self._current:
            self._current = file
            default_strength = int(file.meta("lora_strength", 1.0) * 100)
            if default_strength != self._strength.value():
                self._strength.setValue(default_strength)
            if trigger_words := file.meta("lora_triggers", ""):
                self._trigger_edit.setText(trigger_words)
            self._notify_changed()

    def _set_triggers(self):
        value = self._trigger_edit.text()
        if self._current and self._current.meta("lora_triggers") != value:
            root.files.loras.set_meta(self._current, "lora_triggers", value)

    def _set_default_strength(self):
        if self._current and self._current.meta("lora_strength") != self.strength:
            root.files.loras.set_meta(self._current, "lora_strength", self.strength)
            self._update()

    def remove(self):
        self.removed.emit(self)

    @property
    def strength(self):
        return self._strength.value() / 100

    @strength.setter
    def strength(self, value: float):
        value_int = int(value * 100)
        if value_int != self._strength.value():
            self._strength.setValue(value_int)

    @property
    def value(self):
        if self._current is None:
            return {"name": "", "strength": 1.0, "enabled": True}
        return {
            "name": self._current.id,
            "strength": self.strength,
            "enabled": self._enabled.isChecked(),
        }

    @value.setter
    def value(self, v: dict):
        new_value = root.files.loras.find(v["name"]) or File.remote(v["name"])
        ui_name = self._select.currentText()
        if self._current is None or new_value.id != self._current.id or ui_name != new_value.name:
            self._current = new_value
            index = self._select.findData(new_value.id)
            if index >= 0:
                self._select.setCurrentIndex(index)
            else:
                self._select.setEditText(self._current.name)
        self.strength = v["strength"]
        self._enabled.setChecked(v.get("enabled", True))
        self._update()

    @property
    def is_active(self):
        """False if item is kept alive for reuse but not displayed."""
        return self._is_active

    @is_active.setter
    def is_active(self, value: bool):
        self._is_active = value
        self.setVisible(value)  # isVisible() can be False depending on UI state, even if active

    def start_apply_filter(self):
        self._select.blockSignals(True)

    def apply_filter(self):
        # filter available items _without_ changing current selection
        if self._current and self._current.id != self._select.currentData():
            self._select.setEditText(self._current.name)
        self._select.blockSignals(False)

    def reset(self):
        self._current = None
        self.strength = 1.0
        self._enabled.setChecked(True)
        self._select.setCurrentIndex(0)
        if self._loras.rowCount() > 0:
            self._select_lora()

    def _show_lora_warnings(self, lora: File):
        if client := root.connection.client_if_connected:
            special_loras = [
                file
                for res, file in client.models.resources.items()
                if file is not None and res.startswith("lora-")
            ]
            file_ref = root.files.loras.find(lora.id)
            if file_ref is None or file_ref.source is FileSource.unavailable:
                self._warning_icon.show_message(_lora_not_installed_warning)
                self._warning_text.setText(_lora_not_installed_warning)
                self._warning_text.setVisible(True)
            elif lora.id in special_loras:
                self._warning_icon.show_message(_special_lora_warning)
                self._warning_text.setText(_special_lora_warning)
                self._warning_text.setVisible(True)
            else:
                self._warning_icon.hide()
                self._warning_text.setVisible(False)


_lora_not_installed_warning = _("The LoRA file is not installed on the server.")
_special_lora_warning = _(
    "This LoRA is usually added automatically by a Sampler or Control Layer when needed.\nIt is not required to add it manually here."
)


class LoraList(QWidget):
    value_changed = pyqtSignal()

    open_folder_button: QToolButton | None = None
    last_filter = "All"

    def __init__(self, setting: Setting, parent=None):
        super().__init__(parent)
        self._items: list[LoraItem] = []
        self._loras = FileFilter(root.files.loras)
        self._loras.available_only = True

        self._layout = QVBoxLayout()
        self._layout.setContentsMargins(0, 0, 0, 0)
        self.setLayout(self._layout)

        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_text_layout = QVBoxLayout()
        add_header(header_text_layout, setting)
        header_layout.addLayout(header_text_layout, 5)

        self._add_button = QPushButton(_("Add"), self)
        self._add_button.setMinimumWidth(100)
        self._add_button.clicked.connect(self._add_item)
        header_layout.addWidget(self._add_button, 1)

        self._upload_button = QPushButton(icon("upload"), "  " + _("Upload"), self)
        self._upload_button.setToolTip(_("Import a LoRA file from your local system"))
        self._upload_button.clicked.connect(self._upload_lora)
        header_layout.addWidget(self._upload_button, 1)

        self._filter_combo = QComboBox(self)
        self._filter_combo.currentIndexChanged.connect(self._set_filtered_names)
        header_layout.addWidget(self._filter_combo, 2)

        self._refresh_button = QToolButton(self)
        self._refresh_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self._refresh_button.setIcon(Krita.instance().icon("reload-preset"))
        self._refresh_button.setToolTip(_("Look for new LoRA files"))
        self._refresh_button.clicked.connect(root.connection.refresh)
        header_layout.addWidget(self._refresh_button, 0)

        if settings.server_mode is ServerMode.managed:
            open_folder = self.open_folder_button = QToolButton(self)
            open_folder.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
            open_folder.setIcon(Krita.instance().icon("document-open"))
            open_folder.setToolTip(_("Open folder containing LoRA files"))
            header_layout.addWidget(open_folder, 0)

        self._layout.addLayout(header_layout)

        self._item_list = QVBoxLayout()
        self._item_list.setContentsMargins(0, 0, 0, 0)
        self._layout.addLayout(self._item_list)

        root.files.loras.rowsInserted.connect(self._collect_filters)
        root.files.loras.rowsRemoved.connect(self._collect_filters)
        self._collect_filters()

    def _add_item(self, lora: dict | File | None = None):
        assert self._item_list is not None
        for i in self._items:
            if not i.is_active:
                item = i  # reuse existing item to avoid cost of creating new ones
                item.is_active = True
                break
        else:
            item = LoraItem(self._loras, parent=self)
            item.changed.connect(self._update_item)
            item.removed.connect(self._remove_item)
            self._items.append(item)

        if isinstance(lora, dict):
            item.value = lora
        elif isinstance(lora, File):
            item.value = {"name": lora.id, "strength": 1.0}
        else:
            item.reset()
        self._item_list.addWidget(item)
        self.value_changed.emit()

    def _remove_item(self, item: QWidget):
        # removing and creating items is slow, hiding allows reuse
        item.is_active = False
        self._item_list.removeWidget(item)
        self.value_changed.emit()

    def _update_item(self):
        self.value_changed.emit()

    def _collect_filters(self):
        with SignalBlocker(self._filter_combo):
            self._filter_combo.clear()
            self._filter_combo.addItem(icon("filter"), "All")
            folders = set()
            for lora in root.files.loras:
                if lora.source is not FileSource.unavailable:
                    parts = Path(lora.id).parts
                    for i in range(1, len(parts)):
                        folders.add("/".join(parts[:i]))
            folder_icon = Krita.instance().icon("document-open")
            for folder in sorted(folders, key=lambda x: x.lower()):
                self._filter_combo.addItem(folder_icon, folder)
        self._filter_combo.setCurrentText(LoraList.last_filter)
        self._add_button.setEnabled(root.files.loras.rowCount() > 0)

    def _set_filtered_names(self):
        LoraList.last_filter = self.filter
        for item in self._items:
            item.start_apply_filter()
        self._loras.name_prefix = self.filter_prefix
        for item in self._items:
            item.apply_filter()

    def _upload_lora(self):
        filepath = QFileDialog.getOpenFileName(
            self, _("Select LoRA file"), None, "LoRA files (*.safetensors)"
        )
        if filepath[0]:
            path = Path(filepath[0])
            if client := root.connection.client_if_connected:
                max_size = client.features.max_upload_size
                if max_size and path.stat().st_size > max_size:
                    _show_file_too_large_warning(max_size, self)
                    return
            file = File.local(path, FileFormat.lora, compute_hash=True)
            root.files.loras.add(file)
            self._add_item(file)

    @property
    def filter(self):
        return self._filter_combo.currentText()

    @property
    def filter_prefix(self):
        return self.filter if self.filter != "All" else ""

    @property
    def value(self):
        return [item.value for item in self._items if item.is_active]

    @value.setter
    def value(self, v: list[dict | File]):
        for item in self._items:
            self._remove_item(item)
        for lora in v:
            self._add_item(lora)


def _show_file_too_large_warning(max_size: int, parent=None):
    msg = _("The file is too large to be uploaded. Files up to a size of {size} MB are supported.")
    QMessageBox.warning(parent, _("File too large"), msg.format(size=max_size / (1024**2)))


class SamplerWidget(QWidget):
    value_changed = pyqtSignal()

    def __init__(self, prefix: str, title: str, parent):
        super().__init__(parent)
        self.prefix = prefix
        self._style = None
        self._dirty = False
        self._initializing = True

        expander = ExpanderButton(title, self)

        self._sampler_select = QComboBox(self)
        self._sampler_select.setEditable(True)
        self._scheduler_select = QComboBox(self)
        self._scheduler_select.setEditable(True)
        self._sampler_select.currentIndexChanged.connect(self.notify_changed)
        self._scheduler_select.currentIndexChanged.connect(self.notify_changed)

        info_layout = QHBoxLayout()
        info_layout.addWidget(QLabel(_("Sampler:")))
        info_layout.addWidget(self._sampler_select)
        info_layout.addWidget(QLabel(_("Scheduler:")))
        info_layout.addWidget(self._scheduler_select)

        self._test_combinations_button = QPushButton(_("Test Combinations"), self)
        self._test_combinations_button.setToolTip(
            _(
                "Generates a test batch cycling through all available sampler and scheduler combinations."
            )
        )
        self._test_combinations_button.clicked.connect(self._on_test_combinations_clicked)
        info_layout.addWidget(self._test_combinations_button)
        info_layout.addStretch()

        from .settings_widgets import SliderSetting
        from ..style import StyleSettings

        self._steps = SliderSetting(getattr(StyleSettings, f"{prefix}steps"), self, 1, 100)
        self._steps.value_changed.connect(self.notify_changed)
        self._cfg = SliderSetting(getattr(StyleSettings, f"{prefix}cfg"), self, 0.05, 20.0, multiplier=100, steps=0.05, format="{:.2f}",slider_min_width=300,slider_max_width=400)  
        self._cfg.value_changed.connect(self.notify_changed)

        self._loras = LoraList(getattr(StyleSettings, f"{prefix}loras"), self)
        self._loras.value_changed.connect(self.notify_changed)

        inner_layout = QVBoxLayout()
        inner_layout.setContentsMargins(20, 5, 0, 5)
        inner_layout.addWidget(self._steps)
        inner_layout.addWidget(self._cfg)
        inner_layout.addWidget(self._loras)

        extended_layout = QVBoxLayout()
        extended_layout.setContentsMargins(0, 0, 0, 0)
        extended_layout.addLayout(info_layout)
        extended_layout.addLayout(inner_layout)

        self._extended = QWidget(self)
        self._extended.setLayout(extended_layout)
        expander.toggled.connect(self._extended.setVisible)
        self._extended.setVisible(expander.isChecked())

        layout = QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(expander)
        layout.addWidget(self._extended)
        self.setLayout(layout)
        
        self._update_models()
        QTimer.singleShot(250, self._end_initializing)

    def _end_initializing(self):
        self._initializing = False

    def read(self, style: Style):
        self._style = style
        sampler = getattr(style, f"{self.prefix}sampler", "")
        scheduler = getattr(style, f"{self.prefix}scheduler", "")
        steps = getattr(style, f"{self.prefix}steps", 20)
        cfg = getattr(style, f"{self.prefix}cfg", 7.0)
        loras = getattr(style, f"{self.prefix}loras", [])
        
        with SignalBlocker(self._sampler_select, self._scheduler_select, self._steps, self._cfg):
            self._sampler_select.setCurrentText(sampler)
            self._scheduler_select.setCurrentText(scheduler)
            self._steps.value = steps
            self._cfg.value = cfg
            self._loras.value = loras

    def write(self, style: Style):
        setattr(style, f"{self.prefix}sampler", self._sampler_select.currentText())
        setattr(style, f"{self.prefix}scheduler", self._scheduler_select.currentText())
        setattr(style, f"{self.prefix}steps", int(self._steps.value))
        setattr(style, f"{self.prefix}cfg", self._cfg.value)
        setattr(style, f"{self.prefix}loras", self._loras.value)

    def _update_models(self):
        from ..model.root import root
        if client := root.connection.client_if_connected:
            info = client.models.node_inputs
            try:
                samplers = info.options("KSampler", "sampler_name")
                schedulers = info.options("KSampler", "scheduler")
            except Exception:
                samplers = []
                schedulers = []

            curr_samp = self._sampler_select.currentText()
            curr_sched = self._scheduler_select.currentText()

            with SignalBlocker(self._sampler_select, self._scheduler_select):
                self._sampler_select.clear()
                if samplers:
                    self._sampler_select.addItems(sorted(samplers))
                self._scheduler_select.clear()
                if schedulers:
                    self._scheduler_select.addItems(sorted(schedulers))
                if curr_samp:
                    self._sampler_select.setCurrentText(curr_samp)
                if curr_sched:
                    self._scheduler_select.setCurrentText(curr_sched)

    def notify_changed(self):
        if hasattr(self, "_style") and self._style and not self._initializing:
            self.write(self._style)
            if hasattr(self._style, "changed"):
                self._style.changed.emit(f"{self.prefix}sampler", self._sampler_select.currentText())
        if not self._initializing:
            self.value_changed.emit()

    def setEnabled(self, enabled: bool):
        self._sampler_select.setEnabled(enabled)
        self._scheduler_select.setEnabled(enabled)
        self._steps.setEnabled(enabled)
        self._cfg.setEnabled(enabled)
        self._loras.setEnabled(enabled)
        self._test_combinations_button.setEnabled(enabled)

    def _on_test_combinations_clicked(self):
        if self._style is None:
            return
        if root.connection.state is not ConnectionState.connected or root.connection.client_if_connected is None:
            QMessageBox.warning(self, _("No server connection"), _("Connect to a ComfyUI server before testing sampler combinations."))
            return

        self._test_combinations_button.setEnabled(False)
        task = eventloop.run(self._generate_test_combinations())

        def _on_done(_):
            self._test_combinations_button.setEnabled(True)

        task.add_done_callback(_on_done)


    async def _wait_for_batch_results(self, model, batch_tag: str):
        from ..model.jobs import JobState

        batch_jobs = [job for job in model.jobs if job.params.metadata.get("batch_tag") == batch_tag]
        if not batch_jobs:
            return []

        await eventloop.wait_until(lambda: all(job.state is JobState.finished for job in batch_jobs), iterations=10000)
        return batch_jobs

    def _create_batch_summary_layer(self, model, jobs: list):
        if not jobs:
            return None

        images = []
        labels = []
        max_width = 0
        max_height = 0
        label_height = 40
        spacing = 8
        padding = 6

        for job in jobs:
            if not job.results:
                continue
            image = job.results[0]
            if image is None:
                continue
            images.append(image)
            sampler = job.params.metadata.get("sampler", "")
            scheduler = job.params.metadata.get("scheduler", "")
            labels.append(f"Sampler: {sampler} | Scheduler: {scheduler}")
            max_width = max(max_width, image.width)
            max_height = max(max_height, image.height)

        if not images:
            return None

        count = len(images)
        doc = getattr(model, "document", None)
        doc_extent = doc.extent if doc is not None else Extent(max_width, max_height)
        target_width = max(1, doc_extent.width)

        if max_width == 0:
            return None

        # Choose number of columns that maximizes cell size within document bounds.
        doc_w = doc_extent.width
        doc_h = doc_extent.height
        best = None
        best_score = -1
        for cols in range(1, count + 1):
            rows = math.ceil(count / cols)
            avail_w = max(1, doc_w - padding * 2 - spacing * (cols - 1))
            if doc_h > 0:
                avail_h = max(1, doc_h - padding * 2 - spacing * (rows - 1) - rows * label_height)
            else:
                avail_h = None
            cell_w = avail_w // cols
            cell_h = (avail_h // rows) if avail_h is not None else cell_w
            cell_side = min(cell_w, cell_h)
            score = cell_side
            if score > best_score:
                best_score = score
                best = (cols, rows, cell_w, cell_h)

        if best is None:
            columns = int(math.ceil(math.sqrt(count)))
            rows = math.ceil(count / columns)
            cell_width = max(1, (doc_w - padding * 2 - spacing * (columns - 1)) // columns)
            cell_height = cell_width
        else:
            columns, rows, cell_width, cell_height = best

        # Ensure minimums
        cell_width = max(1, cell_width)
        cell_height = max(1, cell_height)

        scaled_images = []
        for image in images:
            target = Extent(cell_width, cell_height)
            scaled = Image.scale_to_fit(image, target)
            scaled_images.append(scaled)

        total_height = padding * 2 + rows * (label_height + cell_height) + (rows - 1) * spacing

        summary_image = Image.create(Extent(target_width, total_height), fill=Qt.GlobalColor.transparent)
        y = padding

        base_font = QFont()
        base_font.setBold(True)
        base_point = 12
        min_point = 8
        pen = QPen(QColor(255, 255, 255))

        for index, (image, label) in enumerate(zip(scaled_images, labels)):
            row = index // columns
            col = index % columns
            x = padding + col * (cell_width + spacing)
            y_row = padding + row * (label_height + cell_height + spacing)
            label_rect = QRect(x, y_row, cell_width, label_height)

            painter = QPainter(summary_image._qimage)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            painter.fillRect(label_rect, QColor(0, 0, 0, 150))
            painter.setPen(pen)

            # adjust font pixel size so the label fits both horizontally and vertically
            available_text_width = max(4, cell_width - 12)
            available_text_height = max(4, label_height - 4)
            font_local = QFont(base_font)
            # start with a pixel size based on available height
            base_pixel = max(10, int(available_text_height * 0.75))
            min_pixel = 6
            pixel_size = base_pixel
            font_local.setPixelSize(pixel_size)
            metrics = QFontMetrics(font_local)
            # reduce until fits width and height or reach minimum pixel size
            while (metrics.horizontalAdvance(label) > available_text_width or metrics.height() > available_text_height) and pixel_size > min_pixel:
                pixel_size -= 1
                font_local.setPixelSize(pixel_size)
                metrics = QFontMetrics(font_local)

            painter.setFont(font_local)
            painter.drawText(label_rect.adjusted(6, 0, -6, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, label)
            painter.end()

            # Center image within the cell area under the label
            image_x = x + max(0, (cell_width - image.width) // 2)
            image_y = y_row + label_height + max(0, (cell_height - image.height) // 2)
            summary_image.draw_image(image, (image_x, image_y))

        if doc_extent.width > 0 and doc_extent.height > 0:
            max_extent = Bounds(0, 0, doc_extent.width, doc_extent.height)
            if total_height > max_extent.height or target_width > max_extent.width:
                summary_image = Image.crop(summary_image, Bounds(0, 0, max_extent.width, max_extent.height))
                target_width = max_extent.width
                total_height = max_extent.height

        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
        name = _("Test Combinations") + f" ({timestamp})"
        return model.layers.create(name, summary_image, Bounds(0, 0, target_width, total_height), make_active=False)

    async def _generate_test_combinations(self):
        from ..model.model import DocumentModel
        from ..model.jobs import JobKind

        model = root.model_for_active_document()
        log.info("_generate_test_combinations: entered")
        if model is None or self._style is None:
            log.info("_generate_test_combinations: no model or style")
            return

        client = root.connection.client_if_connected
        if client is None:
            return

        try:
            full_samplers = client.models.node_inputs.options("KSampler", "sampler_name")
            full_schedulers = client.models.node_inputs.options("KSampler", "scheduler")
        except Exception:
            full_samplers = []
            full_schedulers = []

        if not full_samplers:
            full_samplers = [self._sampler_select.currentText()] if self._sampler_select.currentText() else []
        if not full_schedulers:
            full_schedulers = [self._scheduler_select.currentText()] if self._scheduler_select.currentText() else []

        if not full_samplers or not full_schedulers:
            QMessageBox.warning(
                self,
                _("No sampler combinations"),
                _("Could not find any sampler or scheduler options on the connected server."),
            )
            return

        dialog = BatchTestSelectionDialog(self, sorted(full_samplers), sorted(full_schedulers))
        log.info("_generate_test_combinations: showing selection dialog")
        if dialog.exec() != QDialog.Accepted:
            log.info("_generate_test_combinations: dialog cancelled")
            return
        log.info("_generate_test_combinations: dialog accepted")

        samplers, schedulers = dialog.get_selected()

        if not samplers or not schedulers:
            QMessageBox.warning(
                self,
                _("Selection Empty"),
                _("Please select at least one sampler and one scheduler."),
            )
            return

        count = len(samplers) * len(schedulers)
        confirm = QMessageBox.question(
            self,
            _("Confirm test run"),
            _(
                "You are about to queue {count} generations for testing. Do you want to proceed?"
            ).format(count=count),
            QMessageBox.Yes | QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return

        batch_tag = str(uuid.uuid4())
        original_sampler = getattr(self._style, f"{self.prefix}sampler")
        original_scheduler = getattr(self._style, f"{self.prefix}scheduler")

        try:
            for sampler in samplers:
                for scheduler in schedulers:
                    # Gesamte Modifikation in einen sicheren Try-Block kapseln
                    try:
                        setattr(self._style, f"{self.prefix}sampler", sampler)
                        setattr(self._style, f"{self.prefix}scheduler", scheduler)
                        with SignalBlocker(self._sampler_select, self._scheduler_select):
                            self._sampler_select.setCurrentText(sampler)
                            self._scheduler_select.setCurrentText(scheduler)

                        input, job_params, original_cond = model._prepare_workflow()
                        if input.sampling is not None:
                            input.sampling.sampler = sampler
                            input.sampling.scheduler = scheduler
                        job_params.metadata["sampler"] = sampler
                        job_params.metadata["scheduler"] = scheduler
                        job_params.metadata["batch_tag"] = batch_tag
                        job_params.name = f"{job_params.name} - (Sampler: {sampler} | Scheduler: {scheduler})"
                        log.info(f"_generate_test_combinations: enqueueing {sampler}/{scheduler}")
                        # Die Validierung und das Enreihen darf bei Fehlschlag nicht die Schleife killen
                        await model.enqueue_jobs(input, JobKind.diffusion, job_params, original_cond, count=1)
                        # Nur pausieren, wenn das Enreihen erfolgreich war
                        await asyncio.sleep(0.1)
                    except Exception as e:
                        log.warning(f"Skipping incompatible combination {sampler}/{scheduler}: {e}")
                        continue

            finished_jobs = await self._wait_for_batch_results(model, batch_tag)
            if finished_jobs:
                self._create_batch_summary_layer(model, finished_jobs)
        finally:
            setattr(self._style, f"{self.prefix}sampler", original_sampler)
            setattr(self._style, f"{self.prefix}scheduler", original_scheduler)
            with SignalBlocker(self._sampler_select, self._scheduler_select):
                self._sampler_select.setCurrentText(original_sampler)
                self._scheduler_select.setCurrentText(original_scheduler)


    def start_batch_test(self):
        if not self.server or not self.server.connected:
            QMessageBox.warning(
                self,
                _("No Connection"),
                _("Please connect to a ComfyUI server first."),
            )
            return

        model = root.current
        if model is None:
            return

        if not model.document:
            QMessageBox.warning(
                self,
                _("No Document"),
                _("Please open a document with a layer first."),
            )
            return

        # Nur Text-Ebene oder Ebenen mit Bilddaten zulassen
        for layer in model.document.layers:
            if layer.type == LayerType.text:
                continue
            try:
                if not layer.has_image_data():
                    QMessageBox.warning(
                        self,
                        _("Invalid Layer"),
                        _("Only text layers or layers with image data are allowed for batch testing."),
                    )
                    return
            except Exception:
                QMessageBox.warning(
                    self,
                    _("Error") + _("Error checking layers"),
                    _("Error checking layers: {}").format(e),
                )
                return

        task = eventloop.run(self._generate_test_combinations())

        def _on_done(future: asyncio.Future):
            try:
                future.result()
            except Exception as e:
                QMessageBox.critical(
                    self,
                    _("Error") + _("Error generating test combinations"),
                    _("Error generating test combinations: {}").format(e),
                )

        task.add_done_callback(_on_done)


class StylePresets(SettingsTab):
    _checkpoint_advanced_widgets: list[SettingWidget]
    _default_sampler_widgets: list[SettingWidget]
    _live_sampler_widgets: list[SettingWidget]

    def __init__(self, server: Server):
        super().__init__(_("Style Presets"))
        self.server = server
        self._dirty = False

        self._style_list = QComboBox(self)
        self._style_list.currentIndexChanged.connect(self._change_style)



        self._duplicate_style_button = QToolButton(self)
        self._duplicate_style_button.setIcon(Krita.instance().icon("duplicate"))
        self._duplicate_style_button.setToolTip(_("Duplicate the current style"))
        self._duplicate_style_button.clicked.connect(self._duplicate_style)

        self._delete_style_button = QToolButton(self)
        self._delete_style_button.setIcon(Krita.instance().icon("deletelayer"))
        self._delete_style_button.setToolTip(_("Delete the current style"))
        self._delete_style_button.clicked.connect(self._delete_style)

        self._refresh_button = QToolButton(self)
        self._refresh_button.setIcon(Krita.instance().icon("reload-preset"))
        self._refresh_button.setToolTip(_("Look for new style files"))
        self._refresh_button.clicked.connect(Styles.list().reload)

        self._open_folder_button = QToolButton(self)
        self._open_folder_button.setIcon(Krita.instance().icon("document-open"))
        self._open_folder_button.setToolTip(_("Open folder containing style files"))
        self._open_folder_button.clicked.connect(self._open_style_folder)

        self._builtin_message = QLabel(_("Built-in styles cannot be modified."), self)
        self._builtin_message.setStyleSheet(f"font-style: italic; color: {theme.highlight};")
        self._builtin_message.setVisible(False)
        self._builtin_copy = QLabel("<a href='copy'>Click to edit a copy</a>", self)
        self._builtin_copy.linkActivated.connect(self._duplicate_style)
        self._builtin_copy.setVisible(False)

        self._show_builtin_checkbox = QCheckBox(_("Show pre-installed styles"), self)
        self._show_builtin_checkbox.setChecked(settings.show_builtin_styles)
        self._show_builtin_checkbox.toggled.connect(self.write)

        style_control_layout = QHBoxLayout()
        style_control_layout.setContentsMargins(0, 0, 0, 0)
        style_control_layout.addWidget(self._style_list)
        style_control_layout.addWidget(self._duplicate_style_button)
        style_control_layout.addWidget(self._delete_style_button)
        style_control_layout.addWidget(self._refresh_button)
        style_control_layout.addWidget(self._open_folder_button)
        builtin_layout = QHBoxLayout()
        builtin_layout.setContentsMargins(6, 1, 1, 1)
        builtin_layout.addWidget(self._builtin_message)
        builtin_layout.addWidget(self._builtin_copy)
        builtin_layout.addStretch()
        builtin_layout.addWidget(self._show_builtin_checkbox)
        frame_layout = QVBoxLayout()
        frame_layout.addLayout(style_control_layout)
        frame_layout.addLayout(builtin_layout)

        frame = QFrame(self)
        frame.setFrameStyle(QFrame.StyledPanel)
        frame.setLineWidth(1)
        frame.setLayout(frame_layout)
        self._layout.addWidget(frame)

        self._style_widgets: dict[str, SettingWidget] = {}

        def add(name: str, widget: SettingWidget):
            self._style_widgets[name] = widget
            self._layout.addWidget(widget)
            widget.value_changed.connect(self.write)
            return widget

        # Create name field with explicit Save button to avoid implicit file creation
        name_widget = TextSetting(StyleSettings.name, self)
        self._style_widgets["name"] = name_widget
        name_widget.value_changed.connect(self._update_name)
        name_widget.value_changed.connect(self.write)

        name_container = QWidget(self)
        name_layout = QHBoxLayout()
        name_layout.setContentsMargins(0, 0, 0, 0)

        name_layout.addWidget(name_widget, 1)
        self._save_style_button = QPushButton("\U0001F4BE", self)
        self._save_style_button.setToolTip(_("Save style to user folder"))
        self._save_style_button.setFixedWidth(26)
        self._save_style_button.clicked.connect(self._save_style)
        name_layout.addWidget(self._save_style_button)
        name_container.setLayout(name_layout)
        self._layout.addWidget(name_container)



        # insert a horizontal line here to separate the style selection from the rest of the settings
        line = QFrame(self)
        line.setFrameShape(QFrame.HLine)
        line.setFrameShadow(QFrame.Sunken)
        self._layout.addWidget(line)

        checkpoints = FileFilter(root.files.checkpoints)
        checkpoints.available_only = True
        self._checkpoint_select = ComboBoxSetting(
            StyleSettings.checkpoints, model=checkpoints, parent=self
        )
        self._checkpoint_select.value_changed.connect(self.write)
        self._style_widgets["checkpoints"] = self._checkpoint_select
        self._checkpoint_select.add_button(
            Krita.instance().icon("reload-preset"),
            _("Look for new checkpoint files"),
            root.connection.refresh,
        )
        self._layout.addWidget(self._checkpoint_select)

        self._checkpoint_warning = QLabel(self)
        self._checkpoint_warning.setStyleSheet(f"font-style: italic; color: {theme.yellow};")
        self._checkpoint_warning.setVisible(False)
        self._layout.addWidget(self._checkpoint_warning, alignment=Qt.AlignmentFlag.AlignRight)

        checkpoint_advanced = ExpanderButton(_("Checkpoint configuration (advanced)"), self)
        checkpoint_advanced.toggled.connect(self._toggle_checkpoint_advanced)
        self._layout.addWidget(checkpoint_advanced)

        self._arch_select: ComboBoxSetting = add(
            "architecture", ComboBoxSetting(StyleSettings.architecture, parent=self)
        )
        self._vae = add("vae", ComboBoxSetting(StyleSettings.vae, parent=self))

        self._clip_skip = add("clip_skip", SpinBoxSetting(StyleSettings.clip_skip, self, 0, 12))
        self._clip_skip_check = self._clip_skip.add_checkbox(_("Override"))
        self._clip_skip_check.toggled.connect(self._toggle_clip_skip)

        self._resolution_spin = add(
            "preferred_resolution",
            SpinBoxSetting(StyleSettings.preferred_resolution, self, 0, 2048, step=8),
        )
        resolution_check = self._resolution_spin.add_checkbox(_("Override"))
        resolution_check.toggled.connect(self._toggle_preferred_resolution)

        self._zsnr = add(
            "v_prediction_zsnr", SwitchSetting(StyleSettings.v_prediction_zsnr, parent=self)
        )

        self._sag = add(
            "self_attention_guidance",
            SwitchSetting(StyleSettings.self_attention_guidance, parent=self),
        )

        self._checkpoint_advanced_widgets = [
            self._arch_select,
            self._vae,
            self._clip_skip,
            self._resolution_spin,
            self._zsnr,
            self._sag,
        ]
        for widget in self._checkpoint_advanced_widgets:
            widget.indent = 1
        self._toggle_checkpoint_advanced(False)

        add("loras", LoraList(StyleSettings.loras, self))
        add("style_prompt", LineEditSetting(StyleSettings.style_prompt, self))
        add("negative_prompt", LineEditSetting(StyleSettings.negative_prompt, self))

        self._edit_style = add(
            "linked_edit_style", ComboBoxSetting(StyleSettings.linked_edit_style, parent=self)
        )

        sdesc = _("Configure sampler type, steps and CFG to tweak the quality of generated images.")
        add_header(self._layout, Setting(_("Sampler Settings"), "", sdesc))

        self._default_sampler = SamplerWidget("quality_", _("Quality Settings (generate and upscale)"), self)
        self._default_sampler.value_changed.connect(self.write)
        self._layout.addWidget(self._default_sampler)

        self._live_sampler = SamplerWidget("performance_", _("Performance Settings (live mode)"), self)
        self._live_sampler.value_changed.connect(self.write)
        self._layout.addWidget(self._live_sampler)

        self._layout.addStretch()

        if settings.server_mode is ServerMode.managed:
            self._checkpoint_select.add_button(
                Krita.instance().icon("document-open"),
                _("Open the folder where checkpoints are stored"),
                self._open_checkpoints_folder,
            )
        if self._style_widgets["loras"].open_folder_button:
            self._style_widgets["loras"].open_folder_button.clicked.connect(self._open_lora_folder)

        self._populate_style_list()
        Styles.list().changed.connect(self._update_style_list)

    @property
    def current_style(self) -> Style:
        styles = Styles.list()
        return styles.find(self._style_list.currentData()) or styles.default

    @current_style.setter
    def current_style(self, style: Style):
        index = self._style_list.findData(style.filename)
        if index >= 0:
            self._style_list.setCurrentIndex(index)
            self._read_style(style)

    def update_model_lists(self):
        with self._write_guard:
            self._read()
            self._default_sampler._update_models()
            self._live_sampler._update_models()

    def _create_style(self):
        cp = self._checkpoint_select.value
        new_style = Styles.list().create(checkpoint=str(cp))
        self.current_style = new_style

    def _duplicate_style(self):
        self.current_style = Styles.list().create(
            self.current_style.filename, copy_from=self.current_style
        )

    def _delete_style(self):
        Styles.list().delete(self.current_style)

    def _open_style_folder(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Styles.list().user_folder)))

    def _populate_style_list(self):
        for style in Styles.list().filtered():
            self._style_list.addItem(f"{style.name} ({style.filename})", style.filename)

    def _update_style_list(self):
        previous_style = self.current_style
        with SignalBlocker(self._style_list):
            self._style_list.clear()
            self._populate_style_list()
            if previous_style is not None:
                index = self._style_list.findData(previous_style.filename)
                if index >= 0:
                    self._style_list.setCurrentIndex(index)
        self._change_style()

    def _update_name(self):
        index = self._style_list.currentIndex()
        style = self.current_style
        self._style_list.setItemText(index, f"{style.name} ({style.filename})")
        Styles.list().name_changed.emit()

    def _save_style(self):
        """Explicitly save the current style to the user styles folder.
        This avoids creating files automatically when merely selecting or
        previewing a style embedded in a document.
        """
        style = self.current_style
        name = self._style_widgets["name"].value
        if not name or not isinstance(name, str):
            QMessageBox.warning(self, _("Error"), _("Please enter a valid name before saving."))
            return

        # Strict filename sanitizing: lowercase, replace any non-ascii-alnum
        # characters (including umlauts, spaces and punctuation) with underscore.
        import string

        def _sanitize_filename(n: str) -> str:
            n_lower = n.lower()
            allowed = set(string.ascii_lowercase + string.digits)
            out_chars = []
            for c in n_lower:
                if c in allowed:
                    out_chars.append(c)
                else:
                    out_chars.append("_")
            return "".join(out_chars)

        sanitized = _sanitize_filename(name)
        filename = f"{sanitized}.json"
        path = Styles.list().user_folder / filename

        # If file exists, ask to overwrite. Only write on explicit confirmation.
        if path.exists():
            reply = QMessageBox.question(
                self,
                _("Overwrite"),
                _("A style with that filename already exists. Overwrite?"),
                QMessageBox.Yes | QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        # Update style filepath and name then persist
        style.filepath = path
        style.name = name
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            style.save()
            try:
                Styles.list().changed.disconnect(self._update_style_list)
            except (TypeError, RuntimeError):
                pass
            Styles.list().reload()
            self._update_style_list()
            self.current_style = Styles.list().find(style.filename) or style
            Styles.list().changed.connect(self._update_style_list)
            QMessageBox.information(self, _("Saved"), _("Style saved to user folder."))
        except Exception as e:
            QMessageBox.warning(self, _("Error"), _(f"Failed to save style: {e}"))
            return
        else:
            self._dirty = False

    def _change_style(self):
        self._read_style(self.current_style)

    def _open_checkpoints_folder(self):
        arch = resolve_arch(self.current_style, root.connection.client_if_connected)
        if arch.is_sdxl_like or arch is Arch.sd15:
            self._open_folder(Path("models/checkpoints"))
        else:
            self._open_folder(Path("models/diffusion_models"))

    def _open_lora_folder(self):
        self._open_folder(Path("models/loras"))

    def _open_folder(self, subfolder: Path):
        if self.server.comfy_dir is not None:
            folder = self.server.path / subfolder
            folder.mkdir(parents=True, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _set_checkpoint_warning(self):
        self._checkpoint_warning.setVisible(False)
        if client := root.connection.client_if_connected:
            warn = []
            preferred_cp = self.current_style.preferred_checkpoint(client.models.checkpoints.keys())
            file = root.files.checkpoints.find(preferred_cp)
            if file is None:
                warn.append(_("The checkpoint used by this style is not installed."))

            arch = resolve_arch(self.current_style, client)
            if file and not client.supports_arch(arch):
                warn.append(
                    _(
                        "This is a {version} checkpoint, but the {version} workload has not been installed.",
                        version=arch.value,
                    )
                )

            if file and file.format is FileFormat.diffusion:
                vae_id = ResourceId(ResourceKind.vae, arch, "default")
                if client.models.resources.get(vae_id.string) is None:
                    paths = search_paths.get(vae_id.string, [])
                    text = _("The VAE for this diffusion model is not installed")
                    text += ": " + ", ".join(str(p) for p in paths)
                    warn.append(text)
                for te in arch.text_encoders:
                    te_id = ResourceId(ResourceKind.text_encoder, Arch.all, te)
                    if client.models.resources.get(te_id.string) is None:
                        paths = search_paths.get(te_id.string, [])
                        text = _("The text encoder for this diffusion model is not installed")
                        text += ": " + ", ".join(str(p) for p in paths)
                        warn.append(text)
            if warn:
                self._checkpoint_warning.setText("\n".join(warn))
                self._checkpoint_warning.setVisible(True)

    def _show_edit_style(self, style: Style):
        arch = resolve_arch(style, root.connection.client_if_connected)
        self._edit_style.visible = not arch.supports_edit

    def _setup_edit_style(self):
        client = root.connection.client_if_connected
        edit_styles = [(_("None"), "")]
        edit_styles.extend(
            (s.name, s.filename)
            for s in filter_supported_styles(Styles.list(), client)
            if s != self.current_style and resolve_arch(s, client).supports_edit
        )
        self._edit_style.set_items(edit_styles)

    def _read_checkpoint(self, style: Style):
        if client := root.connection.client_if_connected:
            checkpoint = style.preferred_checkpoint(client.models.checkpoints.keys())
            self._checkpoint_select.value = checkpoint
        elif style.checkpoints:
            self._checkpoint_select.value = style.checkpoints[0]
        self._set_checkpoint_warning()
        self._show_edit_style(style)

    def _write_checkpoint(self, style: Style):
        value = self._checkpoint_select.value
        if isinstance(value, str) and value != "":
            style.checkpoints = [value]
        self._set_checkpoint_warning()
        self._show_edit_style(style)

    def _toggle_preferred_resolution(self, checked: bool):
        if checked and self._resolution_spin.value == 0:
            sd_ver = resolve_arch(self.current_style, root.connection.client_if_connected)
            self._resolution_spin.value = 640 if sd_ver is Arch.sd15 else 1024
        elif not checked and self._resolution_spin.value > 0:
            self._resolution_spin.value = 0

    def _toggle_clip_skip(self, checked: bool):
        if checked and self._clip_skip.value == 0:
            arch = resolve_arch(self.current_style, root.connection.client_if_connected)
            self._clip_skip.value = 1 if arch is Arch.sd15 else 2
        elif not checked and self._clip_skip.value > 0:
            self._clip_skip.value = 0

    def _toggle_checkpoint_advanced(self, checked: bool):
        for widget in self._checkpoint_advanced_widgets:
            widget.visible = checked

    def _show_builtin_info(self, style: Style):
        is_builtin = Styles.list().is_builtin(style)
        if self._builtin_message.isVisible() != is_builtin:
            self._builtin_message.setVisible(is_builtin)
            self._builtin_copy.setVisible(is_builtin)
            self._checkpoint_select.setEnabled(not is_builtin)
            for widget in self._style_widgets.values():
                widget.setEnabled(not is_builtin)
            for widget in self._checkpoint_advanced_widgets:
                widget.setEnabled(not is_builtin)
            self._default_sampler.setEnabled(not is_builtin)
            self._live_sampler.setEnabled(not is_builtin)
            # Explicit save button is disabled for built-in styles
            try:
                self._save_style_button.setEnabled(not is_builtin)
            except Exception:
                pass

    def _enable_checkpoint_advanced(self):
        arch = resolve_arch(self.current_style, root.connection.client_if_connected)
        if arch.is_sdxl_like:
            valid_archs = (Arch.auto, Arch.sdxl, Arch.illu, Arch.illu_v)
        elif arch.is_flux_like:
            valid_archs = (Arch.auto, Arch.flux, Arch.flux_k)
        elif arch.is_qwen_like:
            valid_archs = (Arch.auto, Arch.qwen, Arch.qwen_e, Arch.qwen_e_p, Arch.qwen_l)
        elif arch.is_flux2:
            valid_archs = (Arch.auto, Arch.flux2_4b, Arch.flux2_9b)
        else:
            valid_archs = (Arch.auto, arch)
        with SignalBlocker(self._arch_select):
            self._arch_select.set_items([(e.value, e.name) for e in valid_archs])
            if self.current_style.architecture in valid_archs:
                self._arch_select.value = self.current_style.architecture
        self._clip_skip_check.setEnabled(arch.supports_clip_skip)
        self._clip_skip.enabled = arch.supports_clip_skip and self.current_style.clip_skip > 0
        self._zsnr.enabled = arch.supports_attention_guidance
        self._sag.enabled = arch.supports_attention_guidance

    def _read_style(self, style: Style):
        with self._write_guard:
            for name, widget in self._style_widgets.items():
                widget.value = getattr(style, name)
            self._default_sampler.read(style)
            self._live_sampler.read(style)
        self._show_builtin_info(style)
        self._read_checkpoint(style)
        self._enable_checkpoint_advanced()
        self._resolution_spin.enabled = style.preferred_resolution > 0
        self._dirty = False

    def is_dirty(self) -> bool:
        """Return True if the current UI state differs from the persisted
        state of the currently selected style (unsaved changes present).
        """
        return self._dirty

    def _read(self):
        self._show_builtin_checkbox.setChecked(settings.show_builtin_styles)
        if client := root.connection.client_if_connected:
            default_vae = cast(str, StyleSettings.vae.default)
            self._style_widgets["vae"].set_items([default_vae] + client.models.vae)
        self._setup_edit_style()
        self._read_style(self.current_style)

    def _write(self):
        if settings.show_builtin_styles != self._show_builtin_checkbox.isChecked():
            settings.show_builtin_styles = self._show_builtin_checkbox.isChecked()
        style = self.current_style
        for name, widget in self._style_widgets.items():
            if widget.value is not None:
                setattr(style, name, widget.value)
        self._write_checkpoint(style)
        self._default_sampler.write(style)
        self._live_sampler.write(style)
        self._enable_checkpoint_advanced()
        self._dirty = True
        # Do NOT persist to disk here. Persist only when user explicitly
        # clicks the Save (💾) button. This prevents accidental filesystem
        # writes when adjusting settings in the dialog.
