"""Viewport clipping, isolated rendering and editor layering regressions."""

from time import monotonic, sleep

import fitz
import pytest
from PySide6.QtCore import QRectF
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication

from core.page_detail_worker import TILE_EDGE, raster_tile
from core.pdf_document import PDFDocument
from ui.canvas import PDFCanvas, RectAnnotationItem
from ui.page_detail import DETAIL_MAX_PIXELS


def _drawing(path):
    with fitz.open() as pdf:
        pdf.new_page(width=595, height=842).insert_text((42, 72), "Cover")
        page = pdf.new_page(width=1684, height=2384)
        page.draw_line((400, 580), (620, 615), color=(0, 0, 0), width=0.3)
        page.draw_line((400, 620), (620, 614), color=(0.8, 0, 0), width=0.45)
        page.insert_text((491, 610), "Detail", fontsize=9)
        pdf.save(path)


def _wait_for(condition, timeout=10):
    app = QApplication.instance()
    deadline = monotonic() + timeout
    while not condition() and monotonic() < deadline:
        app.processEvents()
        sleep(0.002)
    assert condition()


def _open_drawing(tmp_path, size=(880, 660)):
    path = tmp_path / "pack.pdf"
    _drawing(path)
    doc = PDFDocument()
    assert doc.open(str(path))
    canvas = PDFCanvas()
    canvas.resize(*size)
    canvas.show()
    canvas.set_document(doc)
    canvas.set_page(1, immediate=True)
    return canvas, doc


def _zoom(canvas):
    canvas.set_view_scale(2.5)
    z = canvas.raster_scale()
    canvas.centerOn(500 * z, 610 * z)


@pytest.mark.parametrize("rotation", (0, 90, 180, 270))
def test_tile_is_the_corresponding_rotated_crop(rotation):
    with fitz.open() as doc:
        page = doc.new_page(width=493, height=317)
        page.draw_rect(fitz.Rect(73, 45, 182, 101), color=None, fill=(1, 0, 0))
        page.draw_rect(fitz.Rect(191, 97, 292, 182), color=None, fill=(0, 1, 0))
        page.draw_rect(fitz.Rect(210, 13, 319, 70), color=None, fill=(0, 0, 1))
        page.add_rect_annot(fitz.Rect(90, 100, 143, 165))
        page.set_cropbox(fitz.Rect(30.5, 13.25, 460.75, 302.9))
        page.set_rotation(rotation)

        scale = 3.75
        full = page.get_pixmap(matrix=fitz.Matrix(scale, scale))
        tile = raster_tile(page.get_displaylist(), scale, (196, 233, 440, 519))
        full_samples = full.samples_mv
        expected = b"".join(
            full_samples[(row * full.width + tile.x) * 3:
                         (row * full.width + tile.x + tile.width) * 3]
            for row in range(tile.y, tile.y + tile.height)
        )
        assert tile.samples == expected


def test_detail_appears_only_in_viewport_beneath_scene_markup(tmp_path):
    canvas, doc = _open_drawing(tmp_path)
    try:
        z = canvas.raster_scale()
        annotation = RectAnnotationItem(QRectF(475*z, 575*z, 150*z, 70*z), QColor("red"),
                                        QColor("yellow"), 0.25, 1)
        canvas._attach_item(annotation)
        scene_rect = annotation.sceneBoundingRect()
        _zoom(canvas)
        before = canvas.viewport().grab().toImage()
        thumb = canvas.grab_current_thumbnail(140).toImage()
        _wait_for(lambda: bool(canvas._bg_item.detail_tiles) and not canvas._page_detail.busy)
        assert canvas.viewport().grab().toImage() != before
        assert canvas.grab_current_thumbnail(140).toImage() == thumb
        assert annotation.sceneBoundingRect() == scene_rect
        assert canvas.raster_scale() == z
        assert canvas._bg_item.zValue() < annotation.zValue()
        assert canvas._page_detail.source_times_ms
    finally:
        canvas.hide()
        canvas.set_document(None)
        doc.close()
        QApplication.processEvents()


def test_tiles_stay_under_budget_and_release_when_hidden(tmp_path):
    canvas, doc = _open_drawing(tmp_path, size=(2390, 1930))
    try:
        _zoom(canvas)
        _wait_for(lambda: bool(canvas._bg_item.detail_tiles) and not canvas._page_detail.busy)
        tiles = canvas._bg_item.detail_tiles
        assert sum(pix.width() * pix.height() for _, pix in tiles) <= DETAIL_MAX_PIXELS
        assert all(pix.width() <= TILE_EDGE + 2 and pix.height() <= TILE_EDGE + 2 for _, pix in tiles)
        canvas.hide()
        assert not tiles
        assert not canvas._page_detail.busy
        assert canvas._page_detail._worker._process is None
    finally:
        canvas.hide()
        canvas.set_document(None)
        doc.close()
        QApplication.processEvents()


def test_page_change_and_pan_invalidate_in_flight_detail(tmp_path):
    canvas, doc = _open_drawing(tmp_path)
    try:
        _zoom(canvas)
        _wait_for(lambda: canvas._page_detail._worker.busy)
        before = canvas._page_detail._in_flight
        canvas.centerOn(600 * canvas.raster_scale(), 690 * canvas.raster_scale())
        assert canvas._page_detail._request is None
        assert not canvas._bg_item.detail_tiles
        _wait_for(lambda: bool(canvas._bg_item.detail_tiles) and not canvas._page_detail.busy)
        assert canvas._page_detail._request != before
        canvas.centerOn(500 * canvas.raster_scale(), 610 * canvas.raster_scale())
        _wait_for(lambda: canvas._page_detail._worker.busy)
        canvas.set_page(0, immediate=True)
        assert not canvas._bg_item.detail_tiles
        assert canvas._page_detail._worker._process is None
        _wait_for(lambda: not canvas._page_detail.busy)
        assert not canvas._bg_item.detail_tiles or canvas._page_detail._request[2] == 0
    finally:
        canvas.hide()
        canvas.set_document(None)
        doc.close()
        QApplication.processEvents()


def test_stripped_markup_and_lifted_image_are_absent_from_worker_source(tmp_path):
    path = tmp_path / "editable.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page(width=600, height=700)
        image = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 10, 10), False)
        image.clear_with(24)
        page.insert_image(fitz.Rect(50, 50, 150, 150), pixmap=image)
        mark = page.add_rect_annot(fitz.Rect(200, 200, 300, 300))
        mark.set_info(title="rapid-pdf")
        mark.update()
        pdf.save(path)

    doc = PDFDocument()
    assert doc.open(str(path))
    try:
        source, snapshot = doc.detail_worker_source(0)
        assert "path" in source and not snapshot
        doc.delete_tagged_annotations(0)
        source, snapshot = doc.detail_worker_source(0)
        with fitz.open("pdf", snapshot) as worker_doc:
            assert not list(worker_doc[0].annots())
            assert worker_doc[0].get_image_info()
        with fitz.open(path) as disk:
            assert len(list(disk[0].annots())) == 1
            assert disk[0].get_image_info()
        xref = doc.doc[0].get_images()[0][0]
        assert doc.remove_image_placement(0, xref)
        source, snapshot = doc.detail_worker_source(0)
        with fitz.open("pdf", snapshot) as worker_doc:
            assert not list(worker_doc[0].annots())
            assert not worker_doc[0].get_image_info()
    finally:
        doc.close()
