"""Keyboard and mouse reference, using the same tool bindings as the window."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QHeaderView, QLabel, QLineEdit, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout,
)


TOOL_SHORTCUTS = (
    ("select", "Select", "V"), ("pan", "Pan", "H"), ("rect", "Rectangle", "R"),
    ("line", "Line", "L"), ("arrow", "Arrow", "A"), ("text", "Text", "T"),
)

SHORTCUT_GROUPS = (
    ("Markup", (
        *((key, f"{name} tool") for _, name, key in TOOL_SHORTCUTS),
        ("Ctrl+Shift+H", "Highlight selected page text"),
        ("Double-click", "Edit the annotation’s label or text"),
        ("Ctrl+drag", "Duplicate the selected annotation"),
        ("Shift+drag", "Constrain a rectangle to a square or a line or arrow to one axis"),
        ("Shift+drag", "Move a selection along one axis"),
        ("Shift+click", "Add or remove an annotation from selection"),
        ("Arrow keys / Shift+arrow", "Nudge annotations by one or ten pixels"),
        ("Ctrl+] / Ctrl+[", "Bring selected annotations to front / send to back"),
    )),
    ("Editing and search", (
        ("Ctrl+Z / Ctrl+Y", "Undo / Redo"),
        ("Ctrl+C / Ctrl+V", "Copy / Paste"),
        ("Ctrl+A", "Select all annotations, or page text when there are none"),
        ("Delete / Backspace", "Delete annotations or pages in the focused panel"),
        ("Ctrl+F", "Find text in the document"),
        ("Enter / Shift+Enter", "Next / previous result in Find"),
        ("Esc", "Close Find or clear the current text selection"),
    )),
    ("Pages and view", (
        ("Ctrl+G", "Go to a page number or label"),
        ("Alt+Left / Alt+Right", "Return to the previous / next view"),
        ("Ctrl+Shift+B", "Show or hide PDF bookmarks"),
        ("Ctrl+B", "Show or hide the page panel"),
        ("Ctrl+R / Ctrl+Shift+R", "Rotate right / left in a page panel"),
        ("Ctrl+scroll", "Zoom under the pointer"),
        ("Space+drag / Middle-button drag", "Pan temporarily from any tool"),
        ("Scroll past a page edge", "Go to the next or previous page"),
        ("Ctrl++ / Ctrl+- / Ctrl+0", "Zoom or reset thumbnails in Organizer"),
    )),
    ("Files and tabs", (
        ("Ctrl+O", "Open PDFs"),
        ("Ctrl+S / Ctrl+Shift+S", "Save / Save As"),
        ("Ctrl+P", "Print"),
        ("Ctrl+T / Ctrl+W", "Open / close a tab"),
        ("Ctrl+Shift+T", "Reopen a closed tab"),
        ("Ctrl+PgDn / Ctrl+PgUp", "Next / previous tab by position"),
        ("Ctrl+Tab / Ctrl+Shift+Tab", "Switch among recently used tabs"),
        ("Ctrl+Shift+N", "Open a new window"),
        ("Ctrl+,", "Preferences"),
        ("Ctrl+D", "Toggle light and dark mode"),
        ("Ctrl+Q", "Quit Rapid PDF"),
        ("F1", "Open keyboard shortcuts"),
    )),
)


class ShortcutDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Keyboard Shortcuts")
        self.resize(650, 440)
        layout = QVBoxLayout(self)
        self._search = QLineEdit()
        self._search.setPlaceholderText("Filter shortcuts by action or key")
        self._search.setAccessibleName("Filter keyboard shortcuts")
        self._search.setClearButtonEnabled(True)
        layout.addWidget(self._search)
        self._tree = QTreeWidget()
        self._tree.setObjectName("shortcutReference")
        self._tree.setAccessibleName("Keyboard and mouse shortcuts")
        self._tree.setHeaderLabels(["Shortcut", "Action"])
        self._tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self._tree.setUniformRowHeights(True)
        self._tree.setAlternatingRowColors(True)
        for name, commands in SHORTCUT_GROUPS:
            group = QTreeWidgetItem(self._tree, [name])
            group.setFirstColumnSpanned(True)
            font = group.font(0)
            font.setBold(True)
            group.setFont(0, font)
            for key, action in commands:
                QTreeWidgetItem(group, [key, action])
        self._tree.expandAll()
        layout.addWidget(self._tree, 1)
        self._empty = QLabel("No matching shortcuts")
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty.hide()
        layout.addWidget(self._empty, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._search.textChanged.connect(self._filter)
        self._search.setFocus(Qt.FocusReason.OtherFocusReason)

    def _filter(self, term):
        words = term.casefold().split()
        any_visible = False
        for index in range(self._tree.topLevelItemCount()):
            group = self._tree.topLevelItem(index)
            visible = False
            for row in range(group.childCount()):
                item = group.child(row)
                label = f"{group.text(0)} {item.text(0)} {item.text(1)}".casefold()
                matches = all(word in label for word in words)
                item.setHidden(not matches)
                visible |= matches
            group.setHidden(not visible)
            any_visible |= visible
            if visible and words:
                group.setExpanded(True)
        self._empty.setVisible(not any_visible)
        self._tree.setVisible(any_visible)
