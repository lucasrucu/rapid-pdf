"""Reusable markup styles preserve annotations and share one settings store."""

import json

import fitz
import pytest

from PySide6.QtCore import QLineF, QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from core.settings import Settings, set_settings
from ui.canvas import LineAnnotationItem, RectAnnotationItem, TextAnnotationItem
from ui.main_window import MainWindow


RECT_STYLE = {
    "line_width": 4.0, "stroke_color": "#1a4c7e", "fill_color": "#dae6f5",
    "opacity": 0.65, "font_size": 18, "font_color": "#192f56",
}
LINE_STYLE = {"line_width": 3.5, "stroke_color": "#517239", "opacity": 0.75}
TEXT_STYLE = {"font_size": 16, "font_color": "#c03343"}


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(qt_app, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        "schema_version": 1, "appearance": {"theme": "dark", "old_option": True},
        "files": {"default_folder_mode": "last_used"},
        "close": {"confirm_multiple_tabs": False},
        "old_feature": {"keep": 42},
    }), encoding="utf-8")
    store = Settings(path, debounce_ms=0, migrate_legacy=False)
    previous = set_settings(store)
    win = MainWindow()
    filenames = [tmp_path / f"drawing-{i}.pdf" for i in range(2)]
    for filename in filenames:
        with fitz.open() as doc:
            doc.new_page(width=595, height=842)
            doc.save(filename)
    win.resize(960, 700)
    win.show()
    win.open_paths([str(filename) for filename in filenames])
    qt_app.processEvents()
    yield win, store
    for view in win._area.views():
        view.mark_clean()
    win._force_quit = True
    win.close()
    win.deleteLater()
    set_settings(previous)


def _preset(kind, style, name="Inspection"):
    return {"kind": kind, "name": name, "style": style}


def _menu(button):
    button._build_menu()
    return {action.text(): action for action in button._menu.actions() if action.text()}


def _draw(canvas):
    viewport = canvas.viewport()
    start = viewport.rect().center() - QPoint(20, 20)
    end = start + QPoint(55, 45)
    QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(viewport, end)
    QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=end)
    return canvas._page_annotations[0][-1]


def test_saved_style_is_shared_renamed_removed_and_preserves_existing_settings(window, monkeypatch):
    win, store = window
    first, second = win._area.views()
    for view in (first, second):
        view.trigger_tool("rect")
    style = _preset("rect", RECT_STYLE)
    assert first._canvas.apply_style_preset(style)
    first_button = first._toolbar._presets
    second_button = second._toolbar._presets
    empty = _menu(first_button)["No saved styles for this tool"]
    assert not empty.isEnabled()

    monkeypatch.setattr(QInputDialog, "getText", lambda *_args, **_kw: (" Valve & panel ", True))
    _menu(first_button)["Save current style…"].trigger()
    saved = _preset("rect", RECT_STYLE, "Valve & panel")
    assert store.markup.presets == [saved]
    reloaded = Settings(store.path, debounce_ms=0, migrate_legacy=False)
    assert reloaded.markup.presets == [saved]
    assert reloaded.appearance.theme == "dark"
    assert reloaded.raw()["appearance"]["old_option"] is True
    assert reloaded.raw()["old_feature"] == {"keep": 42}
    assert not first.is_dirty() and not second.is_dirty()

    monkeypatch.setattr(QInputDialog, "getText", lambda *_args, **_kw: ("Witness point", True))
    rename = _menu(second_button)["Rename preset"].menu()
    assert [action.text() for action in rename.actions()] == ["Valve && panel"]
    rename.actions()[0].trigger()
    actions = _menu(first_button)
    assert "Witness point" in actions and "Valve && panel" not in actions
    actions["Remove preset"].menu().actions()[0].trigger()
    assert "No saved styles for this tool" in _menu(second_button)
    assert Settings(store.path, migrate_legacy=False).markup.presets == []


def test_case_insensitive_duplicate_is_rejected_without_changing_saved_style(window, monkeypatch):
    win, store = window
    view = win.view
    view.trigger_tool("rect")
    store.markup.presets = [_preset("rect", RECT_STYLE)]
    monkeypatch.setattr(QInputDialog, "getText", lambda *_args, **_kw: ("inspection", True))
    notes = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args: notes.append(args[-1]))
    _menu(view._toolbar._presets)["Save current style…"].trigger()
    assert store.markup.presets == [_preset("rect", RECT_STYLE)]
    assert "already exists" in notes[0]


def test_preset_updates_multiple_selected_rectangles_as_one_edit(window):
    win, store = window
    view = win.view
    canvas = view._canvas
    store.markup.presets = [_preset("rect", RECT_STYLE)]
    first = RectAnnotationItem(QRectF(40, 40, 110, 72), QColor("red"), None, 0.4, 0)
    second = RectAnnotationItem(QRectF(240, 65, 230, 95), QColor("blue"), QColor("pink"), 0.5, 0)
    for item, text in ((first, "Clarify with civil"), (second, "Verify tag")):
        item.text = text
        canvas._attach_item(item)
        item.setSelected(True)

    actions = _menu(view._toolbar._presets)
    assert not actions["Save current style…"].isEnabled()
    assert "Set mixed properties before saving" in actions
    thumbs = []
    view._refresh_current_thumb = lambda: thumbs.append(True)
    actions["Inspection"].trigger()
    assert win.undo_stack().count() == 1
    assert len(thumbs) == 1
    assert view.is_dirty()
    for item in (first, second):
        assert item._stroke.name() == RECT_STYLE["stroke_color"]
        assert item._fill.name() == RECT_STYLE["fill_color"]
        assert item._font_color.name() == RECT_STYLE["font_color"]
        assert item._line_width == 4.0
        assert item._opacity == 0.65
        assert item._font_size == 18
    assert (first.text, second.text) == ("Clarify with civil", "Verify tag")
    assert first.rect() == QRectF(40, 40, 110, 72)
    assert second.rect() == QRectF(240, 65, 230, 95)
    assert _menu(view._toolbar._presets)["Save current style…"].isEnabled()

    win.undo_stack().undo()
    assert first._stroke == QColor("red")
    assert first._fill is None
    assert second._stroke == QColor("blue")
    assert second._fill == QColor("pink")
    assert not view.is_dirty()
    win.undo_stack().redo()
    assert second._font_size == 18
    assert view.is_dirty()


def test_explicit_no_fill_and_no_border_can_be_saved_despite_unused_stroke_colors(window, monkeypatch):
    win, store = window
    view = win.view
    for color, left in (("red", 30), ("blue", 150)):
        item = RectAnnotationItem(QRectF(left, 40, 110, 72), QColor(color), None, 0.5, 0, 0)
        view._canvas._attach_item(item)
        item.setSelected(True)

    monkeypatch.setattr(QInputDialog, "getText", lambda *_args, **_kw: ("Labels only", True))
    save = _menu(view._toolbar._presets)["Save current style…"]
    assert save.isEnabled()
    save.trigger()
    style = store.markup.presets[0]["style"]
    assert style["line_width"] == 0
    assert style["stroke_color"] is None
    assert style["fill_color"] is None


def test_presets_set_new_drawing_defaults_and_keep_tool_families_separate(window):
    win, store = window
    view, canvas = win.view, win.view._canvas
    store.markup.presets = [_preset("rect", RECT_STYLE), _preset("line", LINE_STYLE), _preset("text", TEXT_STYLE)]
    view.trigger_tool("line")
    _menu(view._toolbar._presets)["Inspection"].trigger()
    assert not view.is_dirty()
    assert win.undo_stack().count() == 0
    line = _draw(canvas)
    assert line._color.name() == LINE_STYLE["stroke_color"]
    assert line._line_width == LINE_STYLE["line_width"]
    assert line._opacity == LINE_STYLE["opacity"]
    view.trigger_tool("text")
    _menu(view._toolbar._presets)["Inspection"].trigger()
    assert canvas._font_color.name() == TEXT_STYLE["font_color"]
    assert canvas._font_size == TEXT_STYLE["font_size"]
    assert win.undo_stack().count() == 1
    text = TextAnnotationItem(QPointF(20, 20), "Drive orientation", QColor("black"), 12, 0)
    canvas._attach_item(text)
    text.setSelected(True)
    assert not canvas.apply_style_preset(_preset("line", LINE_STYLE))
    assert win.undo_stack().count() == 1
    assert canvas.apply_style_preset(_preset("text", TEXT_STYLE))
    assert text.text == "Drive orientation"
    assert text._color.name() == TEXT_STYLE["font_color"]
    assert text._font_size == 16
    assert win.undo_stack().count() == 2


def test_line_family_applies_to_both_lines_and_arrows(window):
    win, store = window
    view, canvas = win.view, win.view._canvas
    store.markup.presets = [_preset("line", LINE_STYLE)]
    line = LineAnnotationItem(QLineF(25, 50, 120, 70), QColor("red"), 0.5, 0)
    arrow = LineAnnotationItem(QLineF(155, 70, 290, 90), QColor("red"), 0.5, 0)
    # The Arrow tool supplies a LineAnnotationItem subclass with this same type ID.
    arrow.ann_type = "arrow"
    for item in (line, arrow):
        canvas._attach_item(item)
        item.setSelected(True)
    _menu(view._toolbar._presets)["Inspection"].trigger()
    assert (line._color.name(), arrow._color.name()) == (LINE_STYLE["stroke_color"],) * 2
    assert arrow.ann_type == "arrow"
    assert win.undo_stack().count() == 1


def test_settings_ignore_malformed_presets_and_keep_valid_ones(tmp_path):
    path = tmp_path / "settings.json"
    valid = _preset("text", TEXT_STYLE)
    path.write_text(json.dumps({"markup": {"presets": [
        valid, {**valid, "name": "INSPECTION"}, {"kind": ["garbage"]},
        _preset("line", {**LINE_STYLE, "opacity": -1}),
        _preset("rect", {**RECT_STYLE, "fill_color": "javascript:alert(1)"}),
    ]}}), encoding="utf-8")
    store = Settings(path, migrate_legacy=False)
    assert store.markup.presets == [valid]
    store.markup.presets.clear()
    assert store.markup.presets == [valid]
