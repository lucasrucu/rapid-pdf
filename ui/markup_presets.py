"""The markup inspector's shared saved-style menu."""

from PySide6.QtCore import Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QInputDialog, QMenu, QMessageBox, QToolButton

from core.markup_presets import (
    NAME_LIMIT, normalize_preset, normalize_style, preset_family, preset_key,
)
from core.settings import settings


_FAMILY_LABEL = {"rect": "rectangle", "line": "line or arrow", "text": "text"}


def _rgb(color):
    return color.name() if isinstance(color, QColor) and color.isValid() else None


def _style_from_summary(kind, summary):
    candidate = dict(summary)
    for field in ("stroke_color", "font_color"):
        candidate[field] = _rgb(summary.get(field))
    if kind == "rect":
        fill = summary.get("fill")
        if fill is None or (fill and _rgb(summary.get("fill_color")) is None):
            return None
        candidate["fill_color"] = _rgb(summary.get("fill_color")) if fill else None
    try:
        return normalize_style(kind, candidate)
    except (TypeError, ValueError):
        return None


def _menu_label(name):
    # Qt uses ampersands in QAction labels to mark keyboard mnemonics.
    return name.replace("&", "&&")


class StylePresetsButton(QToolButton):
    apply_requested = Signal(dict)

    def __init__(self):
        super().__init__()
        self.setText("Style presets")
        self.setAccessibleName("Markup style presets")
        self.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._menu = QMenu(self)
        self._rename_menu = QMenu("Rename preset", self._menu)
        self._remove_menu = QMenu("Remove preset", self._menu)
        self._menu.aboutToShow.connect(self._build_menu)
        self.setMenu(self._menu)
        self._family = None
        self._style = None

    def set_context(self, tool, summary):
        types = summary.get("types") or {tool}
        self._family = preset_family(types)
        self._style = _style_from_summary(self._family, summary) if self._family else None
        self.setVisible(any(preset_family((kind,)) for kind in types))
        if self._family is None:
            description = "Select one type of markup to use styles."
        elif summary.get("count", 0):
            description = f"Apply a saved {_FAMILY_LABEL[self._family]} style to the selected markup."
        else:
            description = f"Use a saved {_FAMILY_LABEL[self._family]} style for new markup."
        self.setToolTip(description)
        self.setAccessibleDescription(description)

    def _build_menu(self):
        self._menu.clear()
        self._rename_menu.clear()
        self._remove_menu.clear()
        if self._family is None:
            self._menu.addAction("Select one type of markup").setEnabled(False)
            return
        store = settings()
        presets = [preset for preset in store.markup.presets if preset["kind"] == self._family]
        if presets:
            for preset in presets:
                action = self._menu.addAction(_menu_label(preset["name"]))
                action.triggered.connect(lambda _, key=preset_key(preset): self._apply(key))
        else:
            self._menu.addAction("No saved styles for this tool").setEnabled(False)

        self._menu.addSeparator()
        if store.read_only:
            self._menu.addAction("Settings are read-only").setEnabled(False)
            return

        save = self._menu.addAction("Save current style…", self._save_current)
        if self._style is None:
            save.setEnabled(False)
            self._menu.addAction("Set mixed properties before saving").setEnabled(False)
        if presets:
            self._menu.addMenu(self._rename_menu)
            self._menu.addMenu(self._remove_menu)
            for preset in presets:
                key = preset_key(preset)
                name = _menu_label(preset["name"])
                self._rename_menu.addAction(name, lambda checked=False, k=key: self._rename(k))
                self._remove_menu.addAction(name, lambda checked=False, k=key: self._remove(k))

    @staticmethod
    def _find(key):
        return next((preset for preset in settings().markup.presets if preset_key(preset) == key), None)

    def _apply(self, key):
        if key[0] == self._family:
            preset = self._find(key)
            if preset is not None:
                self.apply_requested.emit(preset)

    def _ask_name(self, title, preset):
        name, accepted = QInputDialog.getText(self, title, "Style name", text=preset["name"])
        if not accepted:
            return None
        try:
            return normalize_preset({**preset, "name": name})
        except (TypeError, ValueError):
            QMessageBox.information(self, title, f"Enter a style name between 1 and {NAME_LIMIT} characters.")
            return None

    def _save_current(self):
        if self._style is None or settings().read_only:
            return
        preset = self._ask_name("Save markup style", {
            "name": "", "kind": self._family, "style": self._style,
        })
        if preset is not None:
            self._write_preset(preset)

    def _rename(self, key):
        if settings().read_only:
            return
        current = self._find(key)
        if current is None:
            return
        preset = self._ask_name("Rename markup style", current)
        if preset is not None:
            self._write_preset(preset, old_key=key)

    def _write_preset(self, preset, old_key=None):
        store = settings()
        if store.read_only:
            return
        presets = store.markup.presets
        key = preset_key(preset)
        if any(preset_key(item) == key and key != old_key for item in presets):
            QMessageBox.information(self, "Markup styles", "A style with that name already exists for this tool.")
            return
        if old_key is None:
            store.markup.presets = [*presets, preset]
        else:
            store.markup.presets = [preset if preset_key(item) == old_key else item for item in presets]

    @staticmethod
    def _remove(key):
        store = settings()
        if not store.read_only:
            store.markup.presets = [preset for preset in store.markup.presets if preset_key(preset) != key]
