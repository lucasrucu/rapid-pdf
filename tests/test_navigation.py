"""Navigation through native bookmarks, links, search hits and PDF labels."""

import fitz
import pytest

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from core.settings import Settings, set_settings
from ui.canvas import RectAnnotationItem
from ui.main_window import MainWindow


LINK_RECT = fitz.Rect(68, 117, 190, 153)
EXTERNAL_RECT = fitz.Rect(270, 117, 390, 153)
DESTINATION = fitz.Point(510, 490)


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(qt_app, tmp_path):
    source_path = tmp_path / "drawings.pdf"
    with fitz.open() as doc:
        doc.new_page(width=595, height=842)
        doc.new_page(width=1684, height=2384)
        doc.new_page(width=595, height=842)
        doc[0].insert_text((80, 138), "Follow this drawing", fontsize=12)
        doc[1].insert_text((520, 500), "Control valve XV-204", fontsize=19)
        doc[0].insert_link({"kind": fitz.LINK_GOTO, "from": LINK_RECT, "page": 1, "to": DESTINATION})
        doc[0].insert_link({"kind": fitz.LINK_URI, "from": EXTERNAL_RECT, "uri": "https://example.invalid/"})
        doc[0].set_rotation(90)
        doc[1].set_rotation(270)
        doc.set_toc([[1, "Drawings", 1], [2, "Valve layout", 2]])
        doc.set_toc_item(1, kind=fitz.LINK_GOTO, pno=2, to=DESTINATION)
        doc.set_page_labels([
            {"startpage": 0, "style": "r", "firstpagenum": 1},
            {"startpage": 1, "prefix": "A-", "style": "D", "firstpagenum": 101},
            {"startpage": 2, "style": "D", "firstpagenum": 2},
        ])
        doc.save(source_path)
    previous = set_settings(Settings(tmp_path / "settings.json", debounce_ms=0,
                                     migrate_legacy=False))
    win = MainWindow()
    win.resize(970, 630)
    win.show()
    win.open_paths([str(source_path)])
    qt_app.processEvents()
    try:
        yield win
    finally:
        win.view.mark_clean()
        win._force_quit = True
        win.close()
        win.deleteLater()
        set_settings(previous)


def _zoom_and_scroll(view, qt_app):
    canvas = view._canvas
    canvas.set_fit_mode(None)
    canvas.set_view_scale(2.1)
    qt_app.processEvents()
    canvas.horizontalScrollBar().setValue(217)
    canvas.verticalScrollBar().setValue(138)


def _page_input(window, text):
    window._page_jump.focus_box()
    edit = window._page_jump._edit
    QTest.keyClicks(edit, text)
    QTest.keyClick(edit, Qt.Key.Key_Return)


def _source_link_point(view, bounds):
    canvas = view._canvas
    source = view._doc.doc[0]
    displayed = (bounds.tl + bounds.br) / 2 * source.rotation_matrix
    point = QPointF(displayed.x, displayed.y) * canvas.raster_scale()
    return canvas.mapFromScene(point), point


def test_lazily_expands_bookmarks_and_history_restores_both_viewports(window, qt_app):
    view = window.view
    assert view._outline is None
    assert not window._back_action.isEnabled()
    window._bookmarks_action.trigger()
    assert view.bookmarks_visible()
    assert view._page_panel.isHidden()
    tree = view._outline._tree
    group = tree.topLevelItem(0)
    assert group.childCount() == 0
    group.setExpanded(True)
    assert group.childCount() == 1
    _zoom_and_scroll(view, qt_app)
    previous = view.navigation_position()
    tree.itemActivated.emit(group.child(0), 0)
    assert view.current_page() == 1
    qt_app.processEvents()
    destination = view.navigation_position()
    assert window._back_action.isEnabled()
    QTest.keyClick(view._canvas, Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    qt_app.processEvents()
    assert view.navigation_position() == previous
    assert window._forward_action.isEnabled()
    QTest.keyClick(view._canvas, Qt.Key.Key_Right, Qt.KeyboardModifier.AltModifier)
    qt_app.processEvents()
    assert view.navigation_position() == destination
    window._bookmarks_action.trigger()
    assert not view.bookmarks_visible()
    assert view._page_panel.isVisible()


def test_uses_resolved_page_of_local_named_bookmark_and_never_uses_external_kind(window, monkeypatch):
    view = window.view
    monkeypatch.setattr(fitz.Document, "get_toc", lambda *_args, **_kwargs: [
        [1, "Rev 0", 2, {"kind": fitz.LINK_NAMED, "page": "2", "view": "Fit", "zoom": 0.0}],
        [1, "Other file", 3, {"kind": fitz.LINK_GOTOR, "file": "other.pdf", "page": 2}],
        [1, "Website", 3, {"kind": fitz.LINK_URI, "uri": "https://example.invalid/"}],
    ])
    view.set_bookmarks_visible(True)
    tree = view._outline._tree
    tree.itemActivated.emit(tree.topLevelItem(0), 0)
    assert view.current_page() == 1
    for index in (1, 2):
        tree.itemActivated.emit(tree.topLevelItem(index), 0)
        assert view.current_page() == 1


def test_native_input_jumps_by_label_or_physical_number_and_reports_missing(window):
    view = window.view
    assert "Current PDF label: i" in window._page_jump._edit.toolTip()
    _page_input(window, "A-101")
    assert view.current_page() == 1
    assert window._page_jump.current_text() == "2"
    assert "Current PDF label: A-101" in window._page_jump._edit.accessibleDescription()
    _page_input(window, "label:2")
    assert view.current_page() == 2
    _page_input(window, "2")
    assert view.current_page() == 1
    _page_input(window, "900")
    assert view.current_page() == 2
    _page_input(window, "A-900")
    assert view.current_page() == 2
    assert "No page matches" in window.statusBar().currentMessage()


def test_click_on_rotated_link_jumps_to_rotated_destination(window, qt_app):
    view = window.view
    canvas = view._canvas
    click, _ = _source_link_point(view, LINK_RECT)
    assert canvas.viewport().rect().contains(click)
    before = view.navigation_position()
    QTest.mouseClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=click)
    qt_app.processEvents()
    assert view.current_page() == 1
    dest = view._doc.doc[1]
    expected = DESTINATION * dest.rotation_matrix
    target = QPointF(expected.x, expected.y) * canvas.raster_scale()
    assert canvas.viewport().rect().contains(canvas.mapFromScene(target))
    assert view.navigate_back()
    assert view.navigation_position() == before


def test_link_drag_and_overlapping_markup_leave_selection_and_drawing_usable(window):
    view = window.view
    canvas = view._canvas
    click, point = _source_link_point(view, LINK_RECT)
    QTest.mousePress(canvas.viewport(), Qt.MouseButton.LeftButton, pos=click)
    QTest.mouseMove(canvas.viewport(), click + QPoint(35, 0))
    QTest.mouseMove(canvas.viewport(), click)
    QTest.mouseRelease(canvas.viewport(), Qt.MouseButton.LeftButton, pos=click)
    assert view.current_page() == 0

    external, _ = _source_link_point(view, EXTERNAL_RECT)
    QTest.mouseClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=external)
    assert view.current_page() == 0
    annotation = RectAnnotationItem(QRectF(point.x() - 24, point.y() - 24, 48, 48),
                                    QColor("red"), QColor("yellow"), 0.5, 0)
    canvas._attach_item(annotation)
    QTest.mouseClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=click)
    assert annotation.isSelected()
    assert view.current_page() == 0

    view.trigger_tool("rect")
    QTest.mousePress(canvas.viewport(), Qt.MouseButton.LeftButton, pos=click)
    QTest.mouseMove(canvas.viewport(), click + QPoint(25, 25))
    QTest.mouseRelease(canvas.viewport(), Qt.MouseButton.LeftButton, pos=click + QPoint(25, 25))
    assert len(canvas._page_annotations[0]) == 2
    assert view.current_page() == 0
    assert not view.can_navigate_back()


def test_search_uses_history_and_page_mutation_clears_invalid_positions(window, qt_app):
    view = window.view
    view.open_search()
    qt_app.processEvents()
    _zoom_and_scroll(view, qt_app)
    previous = view.navigation_position()
    view._search_hits = [(1, fitz.Rect(520, 475, 730, 503))]
    view._search_index = 0
    view._goto_current_hit()
    qt_app.processEvents()
    destination = view.navigation_position()
    assert destination.page == 1
    assert view.navigate_back()
    qt_app.processEvents()
    assert view.navigation_position() == previous
    assert view.navigate_forward()
    qt_app.processEvents()
    assert view.navigation_position() == destination
    view._delete_pages([0])
    assert not view.can_navigate_back()
    assert not view.can_navigate_forward()
    assert not window._back_action.isEnabled()
