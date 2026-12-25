"""Navigate to a physical page number or a PDF page label from the status bar."""

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QValidator
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QSizePolicy, QWidget


class PageAddressValidator(QValidator):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.labels_enabled = False

    def validate(self, text, position):
        # Accept out-of-range numbers so Enter reaches the clamping path.
        normalized = text.strip()
        valid = not normalized or normalized.isdecimal() or self.labels_enabled
        state = self.State.Acceptable if valid else self.State.Invalid
        return state, text, position


class PageJump(QWidget):
    """Current physical page and total, with page labels accepted on entry."""

    page_requested = Signal(int)  # zero-based
    label_not_found = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self._total = 0
        self._current = 0
        self._lookup_label = None

        self._edit = QLineEdit()
        self._edit.setFixedWidth(48)
        self._edit.setAlignment(Qt.AlignmentFlag.AlignRight)
        self._edit.setToolTip("Go to page (Ctrl+G)")
        self._edit.setAccessibleName("Go to page")
        self._edit.installEventFilter(self)
        self._validator = PageAddressValidator(self)
        self._edit.setValidator(self._validator)
        self._edit.returnPressed.connect(self._commit)
        self._edit.editingFinished.connect(self._show_current)

        self._total_label = QLabel()
        self._total_label.setAccessibleName("Total pages")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 6, 0)
        layout.setSpacing(4)
        layout.addWidget(self._edit)
        layout.addWidget(self._total_label)
        self.set_total(0)

    def set_label_resolver(self, resolver):
        self._lookup_label = resolver
        self._validator.labels_enabled = resolver is not None
        self.set_display_label(None)

    def set_display_label(self, label):
        hint = "Enter a page number or PDF label. Use label:12 for a numeric label."
        if label:
            hint = f"Current PDF label: {label}\n{hint}"
        self._edit.setToolTip(f"Go to page (Ctrl+G)\n{hint}")
        self._edit.setAccessibleDescription(hint)

    def set_total(self, total: int):
        self._total = max(0, int(total))
        has_pages = self._total > 0
        self._total_label.setText(f"of {self._total}" if has_pages else "")
        self._total_label.setAccessibleDescription(str(self._total))
        self._edit.setEnabled(has_pages)
        self.setVisible(has_pages)
        if not has_pages:
            self._current = 0
            self._edit.clear()
        elif not self._edit.hasFocus():
            self._show_current()

    def set_current_page(self, page_num: int):
        self._current = max(0, int(page_num))
        if not self._edit.hasFocus():
            self._show_current()

    def current_text(self) -> str:
        return self._edit.text()

    def total_text(self) -> str:
        return self._total_label.text()

    def focus_box(self):
        if self._total > 0:
            self._edit.setFocus(Qt.FocusReason.ShortcutFocusReason)
            self._edit.selectAll()

    def eventFilter(self, watched, event):
        if watched is self._edit and self._lookup_label is not None:
            if event.type() == QEvent.Type.FocusIn:
                self._edit.setFixedWidth(132)
            elif event.type() == QEvent.Type.FocusOut:
                self._edit.setFixedWidth(48)
        return super().eventFilter(watched, event)

    def _show_current(self):
        self._edit.setText(str(self._current + 1) if self._total else "")

    def _commit(self):
        if self._total <= 0:
            return
        text = self._edit.text().strip()
        page = None
        if text:
            try:
                wanted = int(text)
                page = min(max(wanted, 1), self._total) - 1
            except ValueError:
                if self._lookup_label is not None:
                    label = text[6:].strip() if text.casefold().startswith("label:") else text
                    page = self._lookup_label(label)
                    if page is None:
                        self.label_not_found.emit()
        if page is not None:
            self._current = page
        self._show_current()
        if page is not None:
            self.page_requested.emit(page)
