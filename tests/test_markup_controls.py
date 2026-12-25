"""Markup inspector state, preview, drawing constraints, and shortcuts."""

import fitz
import pytest

from PySide6.QtCore import QLineF, QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStyle, QStyleOptionSlider

from ui.canvas import LineAnnotationItem, RectAnnotationItem, TextAnnotationItem
from ui.main_window import MainWindow


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(qt_app, tmp_path):
    filename = tmp_path / "fixture.pdf"
    with fitz.open() as pdf:
        pdf.new_page(width=420, height=500)
        pdf.save(filename)
    win = MainWindow()
    win.resize(880, 650)
    win.show()
    win.open_paths([str(filename)])
    win.view._canvas._flush_pending_render()
    qt_app.processEvents()
    yield win
    win.view.mark_clean()
    win._force_quit = True
    win.close()
    win.deleteLater()


def _rect(canvas, opacity=0.50, color="yellow", size=12):
    item = RectAnnotationItem(QRectF(20, 20, 100, 50), QColor(color), None, opacity, 0)
    item.set_font_size(size)
    canvas._attach_item(item)
    item.setSelected(True)
    return item


def test_properties_follow_selection_and_new_tool_defaults(window):
    canvas, toolbar = window.view._canvas, window.view._toolbar
    toolbar.trigger_tool("rect")
    toolbar._fill_btn.color_changed.emit(QColor("green"))
    toolbar._opacity_spin.setValue(80)
    item = _rect(canvas, opacity=.25, color="red")
    assert toolbar._scope_label.text() == "Selected rectangle"
    assert toolbar._opacity_spin.value() == 25
    assert toolbar._fill_btn.text().endswith("No fill")
    toolbar._opacity_spin.setValue(35)
    assert item._opacity == .35
    canvas._scene.clearSelection()
    assert toolbar._scope_label.text() == "New rectangle"
    assert toolbar._opacity_spin.value() == 80
    assert "No fill" not in toolbar._fill_btn.text()
    toolbar.trigger_tool("line")
    assert toolbar._opacity_spin.value() == 50
    assert not toolbar._line_btn._show_none
    assert toolbar._fill_btn.parentWidget().isHidden()
    toolbar.trigger_tool("text")
    assert toolbar._opacity_group.isHidden()


def test_mixed_appearance_and_undo_refresh_the_controls(window):
    canvas, toolbar = window.view._canvas, window.view._toolbar
    one = _rect(canvas, opacity=.25, color="red", size=12)
    two = _rect(canvas, opacity=.75, color="blue", size=16)
    assert toolbar._scope_label.text() == "2 annotations selected"
    assert toolbar._opacity_spin.text() == "Mixed"
    assert toolbar._size.text() == "Mixed"
    assert toolbar._line_btn.text().endswith("Mixed")
    toolbar._size.setValue(12)
    assert (one._font_size, two._font_size) == (12, 12)
    assert toolbar._size.text() == "12 pt"
    canvas.undo_stack.undo()
    assert (one._font_size, two._font_size) == (12, 16)
    assert toolbar._size.text() == "Mixed"
    canvas.undo_stack.redo()
    assert toolbar._size.text() == "12 pt"


def test_opacity_slider_previews_without_saving_or_refreshing_thumbnails(window):
    canvas, toolbar = window.view._canvas, window.view._toolbar
    item = _rect(canvas, opacity=.50)
    thumb_refreshes = []
    window.view._refresh_current_thumb = lambda: thumb_refreshes.append(True)
    slider = toolbar._opacity_slider
    option = QStyleOptionSlider()
    slider.initStyleOption(option)
    handle = slider.style().subControlRect(
        QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderHandle, slider,
    ).center()
    QTest.mousePress(slider, Qt.MouseButton.LeftButton, pos=handle)
    destination = QPoint(slider.width() * 3 // 4, handle.y())
    QTest.mouseMove(slider, destination)
    assert slider.value() > 50
    assert round(item.pen().color().alphaF() * 100) == slider.value()
    assert item.to_annotation_dict(canvas.raster_scale())["opacity"] == .50
    assert canvas.undo_stack.count() == 0
    assert not thumb_refreshes
    QTest.mouseRelease(slider, Qt.MouseButton.LeftButton, pos=destination)
    assert canvas.undo_stack.count() == 1
    assert item._opacity == slider.value() / 100
    assert len(thumb_refreshes) == 1


def test_text_selection_has_no_opacity_or_noop_undo(window):
    canvas, toolbar = window.view._canvas, window.view._toolbar
    item = TextAnnotationItem(QPointF(20, 20), "Confirm tag", QColor("black"), 12, 0)
    canvas._attach_item(item)
    item.setSelected(True)
    assert toolbar._opacity_group.isHidden()
    canvas.set_opacity(.75)
    assert canvas.undo_stack.count() == 0
    assert not window.view._dirty


@pytest.mark.parametrize("dx,dy", [(60, 40), (-60, 40), (-60, -40), (60, -40)])
def test_shift_square_follows_the_cursor_quadrant(window, dx, dy):
    canvas, toolbar = window.view._canvas, window.view._toolbar
    toolbar.trigger_tool("rect")
    start = QPointF(140, 150)
    end = start + QPointF(dx, dy)
    button = Qt.MouseButton.LeftButton
    modifiers = Qt.KeyboardModifier.ShiftModifier
    for event_type, scene_pos, held in (
        (QMouseEvent.Type.MouseButtonPress, start, button),
        (QMouseEvent.Type.MouseMove, end, button),
        (QMouseEvent.Type.MouseButtonRelease, end, Qt.MouseButton.NoButton),
    ):
        point = QPointF(canvas.mapFromScene(scene_pos))
        event = QMouseEvent(event_type, point, point, button, held, modifiers)
        QApplication.sendEvent(canvas.viewport(), event)
    result = canvas._page_annotations[0][-1].rect()
    assert result.width() == pytest.approx(result.height())
    assert result.center().x() > start.x() if dx > 0 else result.center().x() < start.x()
    assert result.center().y() > start.y() if dy > 0 else result.center().y() < start.y()


def test_shortcuts_reference_and_current_zoom(window, qt_app):
    view = window.view
    window.choose_fit_mode("actual")
    assert window._zoom_display.text() == "100%"
    view._canvas.set_fit_mode(None)
    view._canvas.set_view_scale(1.25 / view.raster_scale())
    assert window._zoom_display.text() == "125%"

    view.open_search()
    QTest.keyClicks(view._search_bar._edit, "rh")
    assert view._search_bar.term() == "rh"
    assert view._canvas._tool == "select"

    QTest.keyClick(view._search_bar._edit, Qt.Key.Key_F1)
    dialog = window._shortcut_dialog
    QTest.keyClicks(dialog._search, "middle-button")
    assert dialog._search.text() == "middle-button"
    assert view._canvas._tool == "select"
    qt_app.processEvents()
    groups = [dialog._tree.topLevelItem(index) for index in range(dialog._tree.topLevelItemCount())]
    assert [group.text(0) for group in groups if not group.isHidden()] == ["Pages and view"]
    dialog.close()


def test_narrow_sidebar_keeps_custom_swatch_and_numeric_controls_in_view(window, qt_app):
    window.resize(720, 540)
    canvas, toolbar = window.view._canvas, window.view._toolbar
    item = _rect(canvas, color="#123456")
    canvas.set_fill_color(QColor("#abc123"))
    canvas.set_font_color(QColor("#654321"))
    qt_app.processEvents()
    area = toolbar._properties_area
    assert area.horizontalScrollBar().maximum() == 0
    assert toolbar._line_btn.text() == item._stroke.name().upper()
    toolbar._properties_toggle.click()
    assert area.isHidden()
    assert toolbar.width() < 200


def test_markup_numeric_editors_do_not_trigger_tool_shortcuts(window, qt_app):
    canvas, toolbar = window.view._canvas, window.view._toolbar
    toolbar.trigger_tool("rect")
    item = _rect(canvas)
    qt_app.processEvents()
    for field, text, expected in (
        (toolbar._weight, "3.5", 3.5),
        (toolbar._size, "18", 18),
    ):
        entry = field.lineEdit()
        entry.setFocus()
        QTest.keyClick(entry, Qt.Key.Key_H)
        assert canvas._tool == "rect"
        entry.selectAll()
        QTest.keyClicks(entry, text)
        QTest.keyClick(entry, Qt.Key.Key_Return)
        assert field.value() == expected
    assert item._line_width == 3.5
    assert item._font_size == 18


def test_legacy_zero_width_line_is_shown_as_a_hairline(window):
    canvas, toolbar = window.view._canvas, window.view._toolbar
    item = LineAnnotationItem(QLineF(20, 20, 100, 100), QColor("black"), .50, 0, 0.0)
    canvas._attach_item(item)
    item.setSelected(True)
    assert toolbar._line_btn.text() == "Black"
    assert toolbar._weight.value() == 0
    assert toolbar._weight.toolTip() == "Hairline"
    assert not toolbar._line_btn._show_none
