"""Adobe-style staged combine.

Each selected PDF first appears as ONE movable card (the whole file) in a
grid you can reorder freely. A card can be expanded into its individual
pages inline (double-click, or the Expand button); pages then move around
like any card, within and across documents. Nothing is merged and nothing
touches disk until Combine is clicked; closing the dialog changes nothing.

The grid deliberately reuses the Organizer's machinery (_DragList's manual
multi-item drop, fanned drag pixmap, edge autoscroll, and _ThumbDelegate's
card painting) so combining feels identical to organizing.
"""

import os

import fitz
from PySide6.QtCore import Qt, QSize, QRect, QEvent
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QVBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QMessageBox, QPushButton,
)

from core.pdf_document import PDFDocument
from ui.organizer import _DragList, _ThumbDelegate, THUMB_W, THUMB_H, ITEM_W, ITEM_H, _PAGE_ID
from ui.scrolling import TrackpadScrollFilter, WHEEL_NOTCH, wheel_pixels

# Item payload: ("unit", src_idx) for a whole-file card,
#               ("page", src_idx, page_idx) for a single page card.
_PAYLOAD = Qt.ItemDataRole.UserRole + 10

_NAME_MAX = 20   # characters of the file name shown on a card label

# Card zoom bounds/step (Ctrl+wheel, Ctrl+Plus/Minus). The chosen zoom is
# remembered for the rest of the app session, not persisted to disk.
_ZOOM_MIN, _ZOOM_MAX, _ZOOM_STEP = 0.5, 2.2, 1.15
_session_state = {"zoom": 1.0}


class CombineDialog(QDialog):
    """Staging area for combining PDFs. Call merged_document() after exec()
    returns Accepted to take ownership of the merged fitz document."""

    def __init__(self, paths: list[str], palette=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Combine PDFs")
        self.setModal(True)
        # Freely resizable; the minimum keeps the controls usable once
        # someone drags it down. The OPENING size is decided below, from the
        # number of cards there actually are (see _size_to_content), not a
        # fixed fraction of the screen: two files no longer pop a
        # near-maximized window with two small cards floating in it.
        self.setMinimumSize(640, 480)
        self._zoom = float(_session_state["zoom"])
        # Unspent Ctrl+wheel travel, in angleDelta units (120 to a notch).
        self._zoom_accum = 0

        self._merged: fitz.Document | None = None
        self._sources: list[dict] = []   # {path, name, short, pd (PDFDocument)}
        errors = []
        for path in paths:
            try:
                pd = PDFDocument()
                pd.doc = fitz.open(path)
                name = os.path.basename(path)
                base = os.path.splitext(name)[0]
                short = base if len(base) <= _NAME_MAX else base[:_NAME_MAX - 1] + "…"
                self._sources.append(
                    {"path": path, "name": name, "short": short, "pd": pd})
            except Exception as e:
                errors.append(f"{os.path.basename(path)}: {e}")
        if errors:
            QMessageBox.critical(self, "Open Error", "\n".join(errors))

        self._setup_ui(palette)
        self._populate()
        self._size_to_content()

    def apply_palette(self, palette):
        """Theme the thumbnail delegate, the same call the page panel, organizer,
        toolbar and canvas take. The palette still arrives by constructor because
        this dialog is built fresh on every Combine and closed again, so it never
        has to survive a light/dark toggle, but the tinting itself now goes
        through the one method name the rest of the UI uses."""
        self._delegate.sel_color = QColor(palette.accent)
        self._delegate.hover_color = QColor(palette.surface_hover)
        self._delegate.text_color = QColor(palette.text_dim)
        self._delegate.sel_text_color = QColor(palette.accent_text)

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _setup_ui(self, palette):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self._expand_btn = QPushButton("Expand into Pages")
        self._expand_btn.setToolTip(
            "Split the selected file card(s) into individual page cards "
            "(double-click a card does the same)")
        self._expand_btn.clicked.connect(self._expand_selected)
        bar.addWidget(self._expand_btn)
        bar.addStretch()
        hint = QLabel("Drag to reorder  ·  Double-click a file card to expand its pages"
                      "  ·  Ctrl+wheel or Ctrl+/- to zoom")
        hint.setStyleSheet("font-size: 10px;")
        bar.addWidget(hint)
        layout.addLayout(bar)

        # Same grid configuration as the Organizer, same drag machinery.
        self._list = _DragList()
        self._list.setViewMode(QListWidget.ViewMode.ListMode)
        self._list.setFlow(QListWidget.Flow.LeftToRight)
        self._list.setWrapping(True)
        self._list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self._list.setMovement(QListWidget.Movement.Static)
        tw, th, iw, ih = self._sizes()
        self._list.setIconSize(QSize(tw, th))
        self._list.setGridSize(QSize(iw, ih))
        self._list.setDragDropMode(QListWidget.DragDropMode.InternalMove)
        self._list.setDefaultDropAction(Qt.DropAction.MoveAction)
        self._list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self._list.setDropIndicatorShown(True)
        self._list.setSpacing(0)
        self._list.setUniformItemSizes(True)
        self._list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        # Trackpad pixel scrolling. Sits in front of the Ctrl+wheel zoom filter
        # below, which it leaves alone: it only handles unmodified wheel events.
        self._trackpad_scroll = TrackpadScrollFilter(self._list)
        self._delegate = _ThumbDelegate(self._list)
        if palette is not None:
            self.apply_palette(palette)
        self._list.setItemDelegate(self._delegate)
        self._list.reordered.connect(lambda order: self._retag())
        self._list.reorder_invalid.connect(self._retag)
        self._list.itemDoubleClicked.connect(self._on_double_clicked)
        layout.addWidget(self._list)

        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        self._combine_btn = QPushButton("Combine")
        self._combine_btn.setDefault(True)
        self._combine_btn.clicked.connect(self._do_combine)
        buttons.addWidget(self._combine_btn)
        layout.addLayout(buttons)

        # Card zoom: Ctrl+wheel on the grid, plus keyboard shortcuts.
        self._list.viewport().installEventFilter(self)
        for keys, delta in ((QKeySequence.StandardKey.ZoomIn, +1),
                            (QKeySequence.StandardKey.ZoomOut, -1)):
            sc = QShortcut(keys, self)
            sc.activated.connect(lambda d=delta: self._zoom_step(d))
        for keys, delta in (("Ctrl+=", +1), ("+", +1), ("-", -1)):
            sc = QShortcut(QKeySequence(keys), self)
            sc.activated.connect(lambda d=delta: self._zoom_step(d))

    def _populate(self):
        for src_idx in range(len(self._sources)):
            self._list.addItem(self._make_unit_item(src_idx))
        self._retag()

    # ------------------------------------------------------------------
    # Cards
    # ------------------------------------------------------------------

    def _sizes(self) -> tuple[int, int, int, int]:
        """(thumb_w, thumb_h, item_w, item_h) at the current zoom."""
        f = self._zoom
        return (max(40, int(THUMB_W * f)), max(52, int(THUMB_H * f)),
                max(56, int(ITEM_W * f)), max(76, int(ITEM_H * f)))

    def _size_to_content(self):
        """Open sized to the cards there actually are, not a fixed 92% of
        the screen every time.

        Before this, a 2-file combine and a 40-file combine opened at
        identical near-maximized size, so the common "combine a couple of
        drawings" case dwarfed its own two cards in a mostly-empty window.
        This lays the starting cards out into a grid (capped at a
        comfortable column count) and sizes the dialog to fit that grid,
        still clamped to the old 640x480 minimum on the small end and to
        92% of the screen on the large end, so a genuinely big combine still
        gets the room it needs. The dialog stays freely resizable either
        way, and the list itself scrolls if cards are added later (Expand).
        """
        screen = self.screen() or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        max_w = int(avail.width() * 0.92)
        max_h = int(avail.height() * 0.92)

        count = max(1, self._list.count())
        _, _, iw, ih = self._sizes()
        # As many columns as fit comfortably, capped so a couple of files
        # don't stretch into one wide row, and never more columns than cards.
        columns = max(1, min(count, 5, max(1, (max_w - 40) // iw)))
        rows = -(-count // columns)   # ceil div

        chrome_w = 48    # dialog margins + a little slack for the scrollbar
        chrome_h = 150   # hint bar + button row + margins + spacing
        width = columns * iw + chrome_w
        height = rows * ih + chrome_h

        width = max(self.minimumWidth(), min(width, max_w))
        height = max(self.minimumHeight(), min(height, max_h))
        self.resize(width, height)

    def _make_unit_item(self, src_idx: int) -> QListWidgetItem:
        src = self._sources[src_idx]
        count = src["pd"].page_count()
        _, _, iw, ih = self._sizes()
        item = QListWidgetItem(QIcon(self._unit_pixmap(src_idx)),
                               f"{src['short']}  ({count} pg)")
        item.setSizeHint(QSize(iw, ih))
        item.setData(_PAYLOAD, ("unit", src_idx))
        item.setToolTip(f"{src['name']}: {count} page(s). "
                        f"Double-click to expand into pages.")
        return item

    def _make_page_item(self, src_idx: int, page_idx: int) -> QListWidgetItem:
        src = self._sources[src_idx]
        tw, _, iw, ih = self._sizes()
        thumb = src["pd"].render_thumbnail(page_idx, max_width=tw)
        item = QListWidgetItem(QIcon(thumb), f"{src['short']}  p.{page_idx + 1}")
        item.setSizeHint(QSize(iw, ih))
        item.setData(_PAYLOAD, ("page", src_idx, page_idx))
        item.setToolTip(f"{src['name']}, page {page_idx + 1}")
        return item

    def _unit_pixmap(self, src_idx: int) -> QPixmap:
        """A 'whole document' card: the first page's thumbnail with a couple
        of offset sheets peeking out behind it, so a file unit reads
        differently from a single page."""
        src = self._sources[src_idx]
        tw, th, _, _ = self._sizes()
        front = src["pd"].render_thumbnail(0, max_width=tw - 14)
        canvas = QPixmap(tw, th)
        canvas.fill(Qt.GlobalColor.transparent)
        p = QPainter(canvas)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        fw, fh = front.width(), front.height()
        x = (tw - fw - 12) // 2
        y = max(0, (th - fh - 12) // 2)
        # Back sheets (plain pages), then the front thumbnail on top.
        p.setPen(QColor(0, 0, 0, 60))
        for off in (12, 6):
            p.setBrush(QColor(255, 255, 255))
            p.drawRect(QRect(x + off, y + off, fw, fh))
        p.drawPixmap(x, y, front)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(QRect(x, y, fw, fh))
        p.end()
        return canvas

    # ------------------------------------------------------------------
    # Zoom (Ctrl+wheel, Ctrl+Plus/Minus, bare +/-)
    # ------------------------------------------------------------------

    def eventFilter(self, obj, event):
        if (obj is self._list.viewport()
                and event.type() == QEvent.Type.Wheel
                and event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            self._zoom_wheel(event)
            return True   # eaten: don't also scroll the grid
        return super().eventFilter(obj, event)

    def _zoom_wheel(self, event):
        """Ctrl+wheel to the zoom ladder, one rung per notch.

        The travel is banked rather than compared directly, because a trackpad
        sends a stream of small deltas where a mouse sends one 120-unit notch.
        Stepping a rung per event would run the grid to its zoom limit off a
        single two-finger pinch. A whole notch still steps exactly one rung.
        """
        pixels = wheel_pixels(event)
        self._zoom_accum += pixels.y() if pixels is not None else event.angleDelta().y()
        steps = int(self._zoom_accum / WHEEL_NOTCH)
        if not steps:
            return
        self._zoom_accum -= steps * WHEEL_NOTCH
        self._zoom_step(1 if steps > 0 else -1)

    def _zoom_step(self, direction: int):
        factor = self._zoom * (_ZOOM_STEP if direction > 0 else 1 / _ZOOM_STEP)
        self._set_zoom(factor)

    def _set_zoom(self, factor: float):
        factor = max(_ZOOM_MIN, min(_ZOOM_MAX, factor))
        if abs(factor - self._zoom) < 1e-3:
            return
        self._zoom = factor
        _session_state["zoom"] = factor   # remembered for this app session
        tw, th, iw, ih = self._sizes()
        self._list.setIconSize(QSize(tw, th))
        self._list.setGridSize(QSize(iw, ih))
        for i in range(self._list.count()):
            item = self._list.item(i)
            payload = item.data(_PAYLOAD)
            item.setSizeHint(QSize(iw, ih))
            if payload[0] == "unit":
                item.setIcon(QIcon(self._unit_pixmap(payload[1])))
            else:
                thumb = self._sources[payload[1]]["pd"].render_thumbnail(
                    payload[2], max_width=tw)
                item.setIcon(QIcon(thumb))
        self._list.viewport().update()

    def _retag(self):
        """Keep _PAGE_ID (the drag machinery's identity role) equal to the
        row, so _DragList's permutation check stays valid after any change."""
        for i in range(self._list.count()):
            self._list.item(i).setData(_PAGE_ID, i)

    # ------------------------------------------------------------------
    # Expand
    # ------------------------------------------------------------------

    def _on_double_clicked(self, item: QListWidgetItem):
        payload = item.data(_PAYLOAD)
        if payload and payload[0] == "unit":
            self._expand_item(self._list.row(item))

    def _expand_selected(self):
        rows = sorted((self._list.row(i) for i in self._list.selectedItems()
                       if (i.data(_PAYLOAD) or ("",))[0] == "unit"),
                      reverse=True)
        if not rows:
            QMessageBox.information(
                self, "Nothing to Expand",
                "Select one or more file cards first (page cards are already "
                "expanded).")
            return
        for row in rows:   # descending, so earlier rows stay valid
            self._expand_item(row)

    def _expand_item(self, row: int):
        item = self._list.item(row)
        payload = item.data(_PAYLOAD)
        if not payload or payload[0] != "unit":
            return
        src_idx = payload[1]
        count = self._sources[src_idx]["pd"].page_count()
        self._list.takeItem(row)
        for offset in range(count):
            self._list.insertItem(row + offset,
                                  self._make_page_item(src_idx, offset))
        self._retag()

    # ------------------------------------------------------------------
    # Combine
    # ------------------------------------------------------------------

    def _do_combine(self):
        if self._list.count() == 0:
            self.reject()
            return
        merged = fitz.open()
        try:
            for i in range(self._list.count()):
                payload = self._list.item(i).data(_PAYLOAD)
                src_doc = self._sources[payload[1]]["pd"].doc
                if payload[0] == "unit":
                    merged.insert_pdf(src_doc)
                else:
                    merged.insert_pdf(src_doc, from_page=payload[2],
                                      to_page=payload[2])
        except Exception as e:
            merged.close()
            QMessageBox.critical(self, "Combine Error", str(e))
            return
        self._merged = merged
        self.accept()

    def merged_document(self) -> fitz.Document | None:
        """Ownership passes to the caller; None if the dialog was cancelled."""
        doc = self._merged
        self._merged = None
        return doc

    # ------------------------------------------------------------------
    # Cleanup: sources are only read, so closing the dialog (either way)
    # leaves every input file untouched on disk.
    # ------------------------------------------------------------------

    def done(self, result: int):
        for src in self._sources:
            try:
                if src["pd"].doc is not None:
                    src["pd"].doc.close()
            except Exception:
                pass
            src["pd"].doc = None
        super().done(result)
