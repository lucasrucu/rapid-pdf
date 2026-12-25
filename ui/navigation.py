"""Document positions and the lazily opened PDF bookmark outline."""

from collections import deque
from dataclasses import dataclass, field
from math import isfinite

import fitz
from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtWidgets import QLabel, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget


@dataclass(frozen=True)
class ViewPosition:
    page: int
    zoom: float
    horizontal: int
    vertical: int
    fit_mode: str | None
    center: tuple[float, float]
    viewport: tuple[int, int]


class NavigationHistory:
    def __init__(self):
        self.back = deque(maxlen=100)
        self.forward = deque(maxlen=100)

    def clear(self):
        self.back.clear()
        self.forward.clear()

    def record(self, previous, current):
        if previous != current:
            self.back.append(previous)
            self.forward.clear()
            return True
        return False

    def travel(self, current, *, backward):
        source, destination = (self.back, self.forward) if backward else (self.forward, self.back)
        if source:
            destination.append(current)
            return source.pop()
        return None


@dataclass(frozen=True)
class Destination:
    page: int
    point: QPointF | None
    zoom: float

    @classmethod
    def from_pdf(cls, details, page_count, *, outline_page=None):
        """MuPDF supplies displayed page points, including rotation and crop."""
        kind = details.get("kind")
        if kind == fitz.LINK_GOTO:
            page = details.get("page")
        elif kind == fitz.LINK_NAMED and isinstance(outline_page, int):
            # get_toc resolves these local names to a one-based page even when
            # its detailed LINK_NAMED record reports a string.
            page = outline_page - 1
        else:
            return None
        if not isinstance(page, int) or not 0 <= page < page_count:
            return None
        point = None
        raw_point = details.get("to")
        if isinstance(raw_point, fitz.Point) and isfinite(raw_point.x) and isfinite(raw_point.y):
            point = QPointF(raw_point.x, raw_point.y)
        raw_zoom = details.get("zoom")
        zoom = raw_zoom if isinstance(raw_zoom, (int, float)) and isfinite(raw_zoom) and raw_zoom > 0 else 0
        return cls(page, point, zoom)


@dataclass
class Bookmark:
    title: str
    target: Destination | None
    children: list["Bookmark"] = field(default_factory=list)


class BookmarkOutline(QWidget):
    activated = Signal(int, object, float)

    def __init__(self):
        super().__init__()
        self.setFixedWidth(210)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(4)
        title = QLabel("Bookmarks")
        title.setObjectName("markupScope")
        layout.addWidget(title)
        self._tree = QTreeWidget()
        self._tree.setHeaderHidden(True)
        self._tree.setAccessibleName("PDF bookmarks")
        self._tree.setUniformRowHeights(True)
        self._tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        self._tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._tree.setIndentation(14)
        self._tree.itemExpanded.connect(self._expand)
        self._tree.itemClicked.connect(self._activate)
        self._tree.itemActivated.connect(self._activate)
        layout.addWidget(self._tree, 1)
        self._empty = QLabel()
        self._empty.setWordWrap(True)
        layout.addWidget(self._empty, 1)

    def load(self, document):
        """Read the outline only on demand. Create child widgets on expansion."""
        roots = []
        stack = []
        try:
            entries = document.get_toc(simple=False)
        except (RuntimeError, ValueError):
            self._show_empty("Bookmarks could not be read.")
            return
        page_count = document.page_count
        for level, title, page, details in entries:
            depth = max(0, min(int(level) - 1, len(stack)))
            del stack[depth:]
            target = Destination.from_pdf(details, page_count, outline_page=page)
            bookmark = Bookmark(title or "Untitled bookmark", target)
            (stack[-1].children if stack else roots).append(bookmark)
            stack.append(bookmark)
        self._tree.clear()
        self._tree.setVisible(bool(roots))
        self._empty.setVisible(not roots)
        if not roots:
            self._empty.setText("This PDF has no bookmarks.")
            return
        for bookmark in roots:
            self._add_item(self._tree, bookmark)

    def _show_empty(self, message):
        self._tree.clear()
        self._tree.hide()
        self._empty.setText(message)
        self._empty.show()

    def _add_item(self, parent, bookmark):
        item = QTreeWidgetItem(parent, [bookmark.title])
        item.setData(0, Qt.ItemDataRole.UserRole, bookmark)
        description = bookmark.title
        if bookmark.target is not None:
            description += f" · page {bookmark.target.page + 1}"
        elif not bookmark.children:
            description += " · no destination in this PDF"
        item.setToolTip(0, description)
        item.setData(0, Qt.ItemDataRole.AccessibleDescriptionRole, description)
        if bookmark.children:
            item.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)

    def _expand(self, item):
        bookmark = item.data(0, Qt.ItemDataRole.UserRole)
        if not item.childCount():
            for child in bookmark.children:
                self._add_item(item, child)

    def _activate(self, item, _column):
        bookmark = item.data(0, Qt.ItemDataRole.UserRole)
        if bookmark.target is not None:
            target = bookmark.target
            self.activated.emit(target.page, target.point, target.zoom)
        elif bookmark.children and not item.isExpanded():
            item.setExpanded(True)
