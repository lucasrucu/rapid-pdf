from PySide6.QtCore import QSignalBlocker, QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractSpinBox, QButtonGroup, QColorDialog, QDoubleSpinBox, QFrame, QHBoxLayout, QLabel,
    QMenu, QScrollArea, QSizePolicy, QSlider, QSpinBox, QToolButton, QVBoxLayout, QWidget,
)

from ui.markup_presets import StylePresetsButton
from ui.shortcuts import TOOL_SHORTCUTS
from ui.theme import LIGHT, themed_icon


COLORS = (
    ("Yellow", "#ffff00"), ("Green", "#00e600"), ("Cyan", "#00c8ff"),
    ("Orange", "#ff8200"), ("Red", "#ff5050"), ("Purple", "#b45aff"),
    ("White", "#ffffff"), ("Black", "#000000"),
)
COLOR_NAMES = {code: name for name, code in COLORS}
TOOL_ICONS = {
    "select": "mdi6.cursor-default-outline", "pan": "mdi6.hand-back-right-outline",
    "rect": "mdi6.rectangle-outline", "line": "mdi6.vector-line",
    "arrow": "mdi6.arrow-top-right", "text": "mdi6.format-text",
}
STYLE_FIELDS = {
    "rect": {"fill", "stroke", "weight", "opacity", "font", "label"},
    "line": {"stroke", "weight", "opacity"},
    "arrow": {"stroke", "weight", "opacity"},
    "text": {"font", "label"},
    "highlight": {"stroke", "opacity", "font", "label"},
    "text_highlight": {"stroke", "opacity"},
}
TOOL_HINTS = {
    "select": "Drag over text, then press Ctrl+Shift+H to highlight.",
    "pan": "Drag to pan. Hold Space to pan from any tool.",
    "rect": "Drag to draw. Hold Shift for a square.",
    "line": "Drag to draw. Hold Shift for a horizontal or vertical line.",
    "arrow": "Drag from tail to tip. Hold Shift to align the arrow.",
    "text": "Click the page to place a text box.",
}


def _swatch(color: QColor, border: str, *, empty=False, mixed=False) -> QIcon:
    pixmap = QPixmap(16, 16)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(QColor(border)))
    if not empty and not mixed:
        painter.setBrush(color)
    painter.drawRoundedRect(1, 1, 13, 13, 3, 3)
    if empty:
        painter.setPen(QPen(QColor("#d04040"), 2))
        painter.drawLine(4, 12, 12, 4)
    elif mixed:
        painter.drawLine(4, 8, 12, 8)
    painter.end()
    return QIcon(pixmap)


class ColorToolButton(QToolButton):
    color_changed = Signal(QColor)
    cleared = Signal()

    def __init__(self, label, recents, *, none_label=None):
        super().__init__()
        self._label = label
        self._recents = recents
        self._none_label = none_label
        self._show_none = bool(none_label)
        self._color = None
        self._empty = False
        self._border = LIGHT.border_strong
        self.setObjectName("styleColor")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._menu = QMenu(self)
        self._menu.aboutToShow.connect(self._rebuild_menu)
        self.setMenu(self._menu)
        self.set_state(None)

    def set_state(self, color, *, empty=False, show_none=None, label=None):
        if label is not None:
            self._label = label
        self._color = color
        self._empty = empty
        if show_none is not None:
            self._show_none = show_none
        if empty:
            state = self._none_label
        elif color is None:
            state = "Mixed"
        else:
            state = COLOR_NAMES.get(color.name(), color.name().upper())
        self.setText(state)
        self.setAccessibleName(self._label)
        self.setAccessibleDescription(state)
        self.setToolTip(f"{self._label}: {state}")
        self._update_icon()

    def _update_icon(self):
        self.setIcon(_swatch(self._color, self._border, empty=self._empty,
                             mixed=self._color is None and not self._empty))

    def apply_palette(self, palette):
        self._border = palette.border_strong
        self._update_icon()

    def _add_color(self, name, color):
        action = self._menu.addAction(_swatch(color, self._border), name)
        action.setCheckable(True)
        action.setChecked(color == self._color and not self._empty)
        action.triggered.connect(lambda _checked, chosen=color: self.color_changed.emit(chosen))

    def _rebuild_menu(self):
        self._menu.clear()
        if self._show_none:
            action = self._menu.addAction(_swatch(None, self._border, empty=True), self._none_label)
            action.setCheckable(True)
            action.setChecked(self._empty)
            action.triggered.connect(self.cleared)
            self._menu.addSeparator()
        for name, code in COLORS:
            self._add_color(name, QColor(code))
        custom_recents = [color for color in self._recents() if color.name() not in COLOR_NAMES]
        if custom_recents:
            self._menu.addSection("Recent colors")
            for color in custom_recents:
                self._add_color(color.name().upper(), color)
        self._menu.addSeparator()
        self._menu.addAction("Custom color…", self._choose_custom)

    def _choose_custom(self):
        color = QColorDialog.getColor(self._color or QColor("black"), self, f"Choose {self._label.lower()} color")
        if color.isValid():
            self.color_changed.emit(color)


class ToolBar(QWidget):
    tool_changed = Signal(str)
    line_color_changed = Signal(QColor)
    fill_color_changed = Signal(QColor)
    fill_cleared = Signal()
    border_cleared = Signal()
    line_width_changed = Signal(float)
    opacity_previewed = Signal(float)
    opacity_changed = Signal(float)
    font_size_changed = Signal(int)
    font_color_changed = Signal(QColor)
    label_requested = Signal()
    preset_requested = Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("ToolBar")
        self.setAccessibleName("Markup")
        self._current_tool = "select"
        self._tool_btns = {}
        self._recents = []
        self._dragging_opacity = False
        self._palette = LIGHT
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._tools = QButtonGroup(self)
        for tools in (TOOL_SHORTCUTS[:2], TOOL_SHORTCUTS[2:]):
            row = QHBoxLayout()
            row.setSpacing(3)
            for tool, name, key in tools:
                button = QToolButton()
                button.setObjectName("markupTool")
                button.setText(name)
                button.setAccessibleName(name)
                button.setAccessibleDescription(f"Shortcut {key}. {TOOL_HINTS[tool]}")
                button.setToolTip(f"{name} ({key})\n{TOOL_HINTS[tool]}")
                button.setIconSize(QSize(18, 18))
                button.setCheckable(True)
                button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
                button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
                button.clicked.connect(lambda _checked, chosen=tool: self.trigger_tool(chosen))
                self._tools.addButton(button)
                self._tool_btns[tool] = button
                row.addWidget(button, 1)
            layout.addLayout(row)
        self._tool_btns["select"].setChecked(True)
        layout.addWidget(self._separator())

        self._properties_toggle = QToolButton()
        self._properties_toggle.setObjectName("propertiesToggle")
        self._properties_toggle.setText("Properties")
        self._properties_toggle.setCheckable(True)
        self._properties_toggle.setChecked(True)
        self._properties_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._properties_toggle.toggled.connect(self._set_properties_open)
        layout.addWidget(self._properties_toggle)
        self._properties_area = QScrollArea()
        self._properties_area.setObjectName("propertiesArea")
        self._properties_area.setWidgetResizable(True)
        self._properties_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._properties_area.setFrameShape(QFrame.Shape.NoFrame)
        self._properties_area.setMinimumHeight(0)
        layout.addWidget(self._properties_area, 1)

        panel = QWidget()
        panel.setObjectName("propertiesPanel")
        fields = QVBoxLayout(panel)
        fields.setContentsMargins(0, 2, 0, 6)
        fields.setSpacing(7)
        self._scope_label = QLabel()
        self._scope_label.setObjectName("markupScope")
        self._scope_label.setWordWrap(True)
        fields.addWidget(self._scope_label)
        self._presets = StylePresetsButton()
        self._presets.apply_requested.connect(self.preset_requested)
        fields.addWidget(self._presets)

        self._fill_btn = self._color_button(fields, "Fill", self.fill_color_changed, none="No fill")
        self._fill_btn.cleared.connect(self.fill_cleared)
        self._line_btn = self._color_button(fields, "Color", self.line_color_changed, none="No border")
        self._line_btn.cleared.connect(self.border_cleared)
        self._border_label = self._line_btn.parentWidget().layout().itemAt(0).widget()

        self._weight = QDoubleSpinBox()
        self._weight.setRange(-1, 30)
        self._weight.setDecimals(1)
        self._weight.setSingleStep(0.5)
        self._weight.setSuffix(" pt")
        self._weight.setSpecialValueText("Mixed")
        self._weight.setKeyboardTracking(False)
        self._weight.valueChanged.connect(self._on_weight)
        self._weight_row = self._field_row("Weight", self._weight)
        fields.addWidget(self._weight_row)

        self._opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self._opacity_slider.setObjectName("markupOpacitySlider")
        self._opacity_slider.setRange(0, 100)
        self._opacity_slider.setAccessibleName("Opacity slider")
        self._opacity_spin = QSpinBox()
        self._opacity_spin.setRange(-1, 100)
        self._opacity_spin.setSuffix("%")
        self._opacity_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self._opacity_spin.setSpecialValueText("Mixed")
        self._opacity_spin.setKeyboardTracking(False)
        self._opacity_spin.valueChanged.connect(self._on_opacity_number)
        self._opacity_slider.sliderPressed.connect(self._begin_opacity)
        self._opacity_slider.valueChanged.connect(self._on_opacity_slider)
        self._opacity_slider.sliderReleased.connect(self._finish_opacity)

        self._opacity_group = QWidget()
        self._opacity_group.setObjectName("markupFieldGroup")
        opacity = QVBoxLayout(self._opacity_group)
        opacity.setContentsMargins(0, 0, 0, 0)
        opacity.setSpacing(2)
        opacity.addWidget(self._field_row("Opacity", self._opacity_spin))
        opacity.addWidget(self._opacity_slider)
        fields.addWidget(self._opacity_group)

        self._label_group = QWidget()
        self._label_group.setObjectName("markupFieldGroup")
        labels = QVBoxLayout(self._label_group)
        labels.setContentsMargins(0, 0, 0, 0)
        labels.setSpacing(7)
        self._label_heading = QLabel("Label")
        self._label_heading.setObjectName("markupScope")
        labels.addWidget(self._label_heading)
        self._font_color_btn = self._color_button(labels, "Text color", self.font_color_changed, caption="Color")
        self._size = QSpinBox()
        self._size.setRange(3, 144)
        self._size.setSpecialValueText("Mixed")
        self._size.setSuffix(" pt")
        self._size.setKeyboardTracking(False)
        self._size.valueChanged.connect(self._on_size)
        labels.addWidget(self._field_row("Text size", self._size))
        self._label_button = QToolButton()
        self._label_button.setObjectName("editMarkupLabel")
        self._label_button.clicked.connect(self.label_requested)
        labels.addWidget(self._label_button)
        fields.addWidget(self._label_group)
        fields.addStretch(1)
        self._properties_area.setWidget(panel)
        self._hint = QLabel()
        self._hint.setObjectName("markupHint")
        self._hint.setWordWrap(True)
        layout.addWidget(self._hint)
        self._set_properties_open(True)
        self.apply_palette(LIGHT)
        self.show_selection({})

    @staticmethod
    def _separator():
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        return line

    @staticmethod
    def _field_row(name, control):
        row = QWidget()
        row.setObjectName("markupFieldGroup")
        if isinstance(control, QAbstractSpinBox):
            control.setObjectName("markupNumber")
            control.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        label = QLabel(name)
        label.setBuddy(control)
        control.setAccessibleName(name)
        layout.addWidget(label, 1)
        layout.addWidget(control)
        return row

    def _color_button(self, layout, name, signal, *, none=None, caption=None):
        button = ColorToolButton(name, lambda: self._recents, none_label=none)
        button.color_changed.connect(self._remember_color)
        button.color_changed.connect(signal)
        layout.addWidget(self._field_row(caption or name, button))
        button.setAccessibleName(name)
        return button

    def _remember_color(self, color):
        self._recents = [color, *(recent for recent in self._recents if recent != color)][:6]

    def _set_properties_open(self, opened):
        self._properties_toggle.setArrowType(Qt.ArrowType.DownArrow if opened else Qt.ArrowType.RightArrow)
        self._properties_toggle.setAccessibleDescription("Expanded" if opened else "Collapsed")
        self._properties_area.setVisible(opened)
        self._hint.setVisible(opened)
        self.setFixedWidth(216 if opened else 188)

    def _begin_opacity(self):
        self._dragging_opacity = True

    def _on_opacity_slider(self, value):
        with QSignalBlocker(self._opacity_spin):
            self._opacity_spin.setValue(value)
        if self._dragging_opacity:
            self.opacity_previewed.emit(value / 100)
        else:
            self.opacity_changed.emit(value / 100)

    def _finish_opacity(self):
        if self._dragging_opacity:
            self._dragging_opacity = False
            if self._opacity_spin.value() >= 0:
                self.opacity_changed.emit(self._opacity_slider.value() / 100)

    def _on_opacity_number(self, value):
        if value >= 0:
            with QSignalBlocker(self._opacity_slider):
                self._opacity_slider.setValue(value)
            self.opacity_changed.emit(value / 100)

    def _on_size(self, value):
        if value >= 4:
            self.font_size_changed.emit(value)

    def _on_weight(self, value):
        if value >= 0:
            self.line_width_changed.emit(value)

    def apply_palette(self, palette):
        self._palette = palette
        self._retint_icons()
        for button in (self._fill_btn, self._line_btn, self._font_color_btn):
            button.apply_palette(palette)

    def _retint_icons(self):
        for tool, button in self._tool_btns.items():
            color = self._palette.accent_text if button.isChecked() else self._palette.text_dim
            button.setIcon(themed_icon(TOOL_ICONS[tool], color))

    def show_selection(self, summary):
        self._dragging_opacity = False
        types = summary.get("types") or set()
        count = summary.get("count", 0)
        active_types = types or {self._current_tool}
        fields = set.intersection(*(STYLE_FIELDS.get(kind, set()) for kind in active_types))
        title = dict((tool, name) for tool, name, _ in TOOL_SHORTCUTS)
        if count == 1:
            kind = next(iter(types))
            name = title.get(kind, "highlight" if kind == "text_highlight" else kind)
            self._scope_label.setText(f"Selected {name.lower()}")
        elif count > 1:
            self._scope_label.setText(f"{count} annotations selected")
        else:
            self._scope_label.setText(f"New {title[self._current_tool].lower()}" if fields else "")
        self._scope_label.setVisible(bool(fields) or count > 0)
        self._hint.setText(TOOL_HINTS[self._current_tool])
        self._fill_btn.parentWidget().setVisible("fill" in fields)
        self._line_btn.parentWidget().setVisible("stroke" in fields)
        self._weight_row.setVisible("weight" in fields)
        self._opacity_group.setVisible("opacity" in fields)
        self._label_group.setVisible("font" in fields)
        self._label_button.setVisible("label" in fields and count == 1)
        label = "text" if active_types == {"text"} else "label"
        action = "Edit" if summary.get("text") else "Add"
        self._label_button.setText(f"{action} {label}…")
        self._label_heading.setText("Text" if active_types == {"text"} else "Label")
        opacity = summary.get("opacity")
        size = summary.get("font_size")
        weight = summary.get("line_width")
        self._fill_btn.set_state(summary.get("fill_color"), empty=summary.get("fill") is False)
        is_rect = active_types == {"rect"}
        line_label = "Border" if is_rect else "Stroke"
        no_border = is_rect and weight == 0
        self._line_btn.set_state(summary.get("stroke_color"), empty=no_border, show_none=is_rect,
                                 label=line_label)
        self._border_label.setText(line_label)
        self._font_color_btn.set_state(summary.get("font_color"))
        self._weight.setToolTip("Hairline" if active_types == {"line"} and weight == 0 else "")
        with (QSignalBlocker(self._size), QSignalBlocker(self._weight),
              QSignalBlocker(self._opacity_spin), QSignalBlocker(self._opacity_slider)):
            self._size.setValue(3 if size is None else size)
            self._weight.setValue(-1 if weight is None else weight)
            percent = round(opacity * 100) if opacity is not None else -1
            self._opacity_spin.setValue(percent)
            self._opacity_slider.setValue(percent if percent >= 0 else 50)
        self._presets.set_context(self._current_tool, summary)

    def trigger_tool(self, tool):
        if tool in self._tool_btns:
            self._current_tool = tool
            self._tool_btns[tool].setChecked(True)
            self._retint_icons()
            self.tool_changed.emit(tool)
