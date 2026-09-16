"""The Combine dialog opens sized to its content, not to 92% of the screen.

Reported: combining just a couple of PDFs still popped a near-maximized
window with two small cards floating in it. `CombineDialog.__init__` used to
call `self.resize(int(avail.width() * 0.92), int(avail.height() * 0.92))`
unconditionally, so a 2-file combine and a 40-file combine opened at
identical size. `_size_to_content` (ui/combine_dialog.py) replaces that with
a size computed from the actual card grid, still clamped between the old
640x480 minimum and the old 92%-of-screen ceiling so a genuinely large
combine still gets the room it needs.

Offscreen (see conftest) reports a stable synthetic screen, so this compares
against that screen's own geometry rather than a hard-coded number.
"""

import fitz
import pytest

from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication

from ui.combine_dialog import CombineDialog, _session_state


@pytest.fixture(scope="module")
def qt_app():
    yield QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _reset_zoom():
    """The chosen zoom is remembered for the rest of the app session
    (`_session_state`), which would otherwise leak between tests and this
    module's assumption of the base card size."""
    previous = dict(_session_state)
    _session_state["zoom"] = 1.0
    yield
    _session_state.clear()
    _session_state.update(previous)


def _make_pdfs(tmp_path, count: int) -> list[str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    paths = []
    for i in range(count):
        doc = fitz.open()
        doc.new_page()
        p = tmp_path / f"doc{i}.pdf"
        doc.save(str(p))
        doc.close()
        paths.append(str(p))
    return paths


def _avail(dlg):
    screen = dlg.screen() or QGuiApplication.primaryScreen()
    return screen.availableGeometry()


def test_a_couple_of_files_opens_much_smaller_than_the_old_near_maximized_size(
        qt_app, tmp_path):
    paths = _make_pdfs(tmp_path, 2)
    dlg = CombineDialog(paths)
    try:
        avail = _avail(dlg)
        old_w, old_h = int(avail.width() * 0.92), int(avail.height() * 0.92)
        assert dlg.width() < old_w
        assert dlg.height() < old_h
        # Never smaller than the floor that keeps the controls usable.
        assert dlg.width() >= dlg.minimumWidth()
        assert dlg.height() >= dlg.minimumHeight()
    finally:
        dlg.done(0)


def test_a_single_file_still_respects_the_usable_minimum(qt_app, tmp_path):
    paths = _make_pdfs(tmp_path, 1)
    dlg = CombineDialog(paths)
    try:
        assert dlg.width() >= 640
        assert dlg.height() >= 480
    finally:
        dlg.done(0)


def test_many_files_grow_the_dialog_and_still_get_the_old_screen_sized_room(
        qt_app, tmp_path):
    few = CombineDialog(_make_pdfs(tmp_path / "few", 2))
    many = CombineDialog(_make_pdfs(tmp_path / "many", 40))
    try:
        avail = _avail(many)
        max_w, max_h = int(avail.width() * 0.92), int(avail.height() * 0.92)
        # A big combine still ends up noticeably roomier than a small one...
        assert many.height() > few.height()
        # ...but is never pushed past the screen, same ceiling as before.
        assert many.width() <= max_w
        assert many.height() <= max_h
    finally:
        few.done(0)
        many.done(0)


def test_the_dialog_stays_freely_resizable(qt_app, tmp_path):
    """Sizing to content must not clamp the window in place: a big combine
    is still something Lucas can drag bigger, and a small one bigger still."""
    dlg = CombineDialog(_make_pdfs(tmp_path, 2))
    try:
        assert dlg.maximumWidth() >= 16_000_000   # Qt's "unbounded" sentinel
        assert dlg.maximumHeight() >= 16_000_000
    finally:
        dlg.done(0)
