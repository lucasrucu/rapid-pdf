"""Explicit page and recognition-language choices for Enhance for Search."""

from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel, QVBoxLayout,
)

from core.ocr_worker import OCR_LANGUAGES


class OcrOptionsDialog(QDialog):
    def __init__(self, current_page: int, selection: list[int], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Enhance for Search")

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Add searchable text to scanned pages."))

        fields = QFormLayout()
        self.pages = QComboBox()
        self.pages.addItem("Current page", [current_page])
        if selection and selection != [current_page]:
            label = "Selected page" if len(selection) == 1 else f"Selected pages ({len(selection)})"
            self.pages.addItem(label, selection)
        self.pages.addItem("Entire PDF", None)
        fields.addRow("&Pages", self.pages)

        self.languages = QComboBox()
        for code, label in OCR_LANGUAGES.items():
            self.languages.addItem(label, code)
        fields.addRow("&Language", self.languages)
        layout.addLayout(fields)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        run = buttons.addButton("Run OCR", QDialogButtonBox.ButtonRole.AcceptRole)
        run.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
