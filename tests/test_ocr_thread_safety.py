"""Regressions for OCR isolation, cancellation, and render buffer lifetime."""

import ast
import pathlib
import threading
import time

import fitz
import pytest

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QMessageBox, QProgressDialog

from core.ocr_worker import OCRWorker, OcrResult, OcrScan, _running_ocr, run_ocr_enhance
from core.pdf_document import PDFDocument

REPO = pathlib.Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def qt_app():
    yield QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def never_opens_a_dialog(monkeypatch):
    """Fail an unexpected modal instead of blocking the offscreen test."""
    for name in ("question", "warning", "critical", "information", "about"):
        monkeypatch.setattr(
            QMessageBox, name,
            staticmethod(lambda *a, n=name, **k: pytest.fail(
                f"QMessageBox.{n} opened: {a[1:3]}")))


def a_text_pdf(path, text="Already searchable"):
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 144), text, fontsize=18)
    doc.save(str(path))
    doc.close()
    return str(path)


def a_scanned_pdf(path, pages=2):
    """A PDF with no extractable text on any page, so `page_has_text` says
    every one of them needs OCR (real scans get this for free; a blank page
    is the cheap equivalent)."""
    doc = fitz.open()
    for _ in range(pages):
        doc.new_page()
    doc.save(str(path))
    doc.close()
    return str(path)


# ----------------------------------------------------------------------
# Crash 2: the worker never sees the live document
# ----------------------------------------------------------------------

def test_the_worker_is_built_from_bytes_not_from_a_document():
    """The constructor is the guarantee. If it cannot be handed a document,
    it cannot drive one from the wrong thread."""
    import inspect

    names = list(inspect.signature(OCRWorker.__init__).parameters)
    assert names[1] == "source_bytes", (
        "OCRWorker's first argument is what decides whether the worker thread "
        f"can reach the UI thread's document. Got {names}"
    )


def test_running_the_worker_leaves_the_live_document_alone(qt_app, tmp_path):
    """Run the worker body and check the source document was not touched.

    Deliberately a document that already HAS text, so no page needs OCR and
    the test costs nothing: what is being asserted is ownership, not OCR.
    """
    path = a_text_pdf(tmp_path / "text.pdf")
    live = PDFDocument()
    assert live.open(path)
    original = live.doc
    before = live.text_layer_report()

    seen = []
    worker = OCRWorker(live.doc.tobytes())
    worker.finished.connect(seen.append)
    worker.run()

    assert seen == [OcrScan([], skipped=1, errors=[], cancelled=False)]
    assert live.doc is original, "the live document object was swapped underneath"
    assert live.text_layer_report() == before
    live.close()


def test_the_worker_returns_positions_without_editing_the_live_pdf(qt_app, tmp_path):
    """A scan yields coordinates and words while the live handle stays unmodified."""
    doc = fitz.open()
    page = doc.new_page(width=300, height=150)
    page.insert_text((30, 80), "RASTER ONLY", fontsize=24)
    raster = doc[0].get_pixmap(dpi=150)
    doc.close()

    flat = fitz.open()
    flat_page = flat.new_page(width=300, height=150)
    flat_page.insert_image(fitz.Rect(0, 0, 300, 150), pixmap=raster)
    path = tmp_path / "scanned.pdf"
    flat.save(str(path))
    flat.close()

    live = PDFDocument()
    assert live.open(str(path))
    assert live.text_layer_report() == [0], "precondition: no text layer"

    seen = []
    worker = OCRWorker(live.doc.tobytes())
    worker.finished.connect(seen.append)
    worker.run()

    [(page_num, words)] = seen[0].words
    assert page_num == 0
    assert [word[-1] for word in words] == ["RASTER", "ONLY"]
    assert live.text_layer_report() == [0], (
        "the worker changed the LIVE document, which is the data race this "
        "rewrite exists to remove"
    )
    live.close()


def test_replace_from_bytes_keeps_the_path_and_swaps_the_content(tmp_path):
    """A generic content replacement preserves the original save location."""
    path = a_text_pdf(tmp_path / "before.pdf", "BEFORE")
    live = PDFDocument()
    assert live.open(path)

    replacement = fitz.open()
    replacement.new_page().insert_text((72, 144), "AFTER", fontsize=18)
    replacement.new_page()
    payload = replacement.tobytes()
    replacement.close()

    assert live.replace_from_bytes(payload) is True
    assert live.path == path, "the document lost its path and would Save As"
    assert live.page_count() == 2
    assert "AFTER" in live.doc[0].get_text()
    live.close()


def test_replace_from_bytes_refuses_rubbish_without_losing_the_document(tmp_path):
    path = a_text_pdf(tmp_path / "keep.pdf", "KEEP")
    live = PDFDocument()
    assert live.open(path)

    assert live.replace_from_bytes(b"") is False
    assert live.replace_from_bytes(b"not a pdf at all") is False
    assert live.is_open(), "a bad payload closed the document it failed to replace"
    assert "KEEP" in live.doc[0].get_text()
    live.close()


def test_run_ocr_enhance_hands_the_worker_bytes(qt_app, tmp_path, monkeypatch):
    """The wiring, not the worker: whatever `run_ocr_enhance` builds the worker
    with is what crosses the thread boundary."""
    from PySide6.QtWidgets import QWidget

    captured = {}

    class Spy(OCRWorker):
        def __init__(self, source_bytes, *a, **kw):
            captured["arg"] = source_bytes
            super().__init__(source_bytes, *a, **kw)

    monkeypatch.setattr("core.ocr_worker.OCRWorker", Spy)

    live = PDFDocument()
    assert live.open(a_text_pdf(tmp_path / "wire.pdf"))
    parent = QWidget()
    thread, worker = run_ocr_enhance(parent, live, lambda *a: None)
    assert thread.wait(5000)
    qt_app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    assert isinstance(captured["arg"], bytes)
    assert captured["arg"].startswith(b"%PDF"), (
        "the worker was handed something other than a serialised document"
    )
    live.close()


# ----------------------------------------------------------------------
# Crash 3: QImage must never be built over an unnamed temporary
# ----------------------------------------------------------------------

def test_qimage_is_never_constructed_over_a_temporary_buffer():
    """QImage borrows its buffer, so the buffer needs a name that outlives it.

    A source rule, for the same reason as the winId one in
    tests/test_tear_off_crash.py: the defect is a lifetime, and a lifetime bug
    that reads intact freed memory nine times out of ten cannot be caught by
    asserting on behaviour. `QImage(bytes(pix.samples), ...)` and
    `QImage(pix.samples, ...)` are both temporaries; only a plain name is safe.
    """
    source = (REPO / "core" / "pdf_document.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    bad = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "QImage"):
            continue
        if not node.args:
            continue
        first = node.args[0]
        if not isinstance(first, ast.Name):
            bad.append((node.lineno, type(first).__name__))

    assert not bad, (
        "QImage does not copy the buffer it is handed. Bind it to a local name "
        "that outlives the QImage instead of passing an expression, or the "
        "image points at freed memory: "
        f"{bad}"
    )


def test_rendering_the_same_page_twice_agrees(tmp_path):
    """A cheap liveness check on the render path after the buffer change.

    Not proof of the fix (freed memory usually still reads correctly), but it
    would catch a bound-buffer change that got the stride or the format wrong.
    """
    path = a_text_pdf(tmp_path / "render.pdf", "RENDER ME")
    doc = PDFDocument()
    assert doc.open(path)

    first = doc.render_page(0, zoom=1.5)
    second = doc.render_page(0, zoom=1.5)

    assert not first.isNull() and not second.isNull()
    assert first.size() == second.size()
    assert first.toImage() == second.toImage()
    doc.close()


# ----------------------------------------------------------------------
# Crash 4: closing a tab/window mid-OCR must not crash or resurrect it
# ----------------------------------------------------------------------

def _blocking_ocr_recognition(started: threading.Event, release: threading.Event):
    """A stand-in for `PDFDocument.recognize_ocr_page` that stops precisely where a
    close needs to catch it: after the worker thread has genuinely started
    on a page, before it has finished. Real Tesseract timing would make this
    race non-deterministic; these two events make it exact.
    """
    def recognize(self, page_num, language="eng", dpi=150):
        started.set()
        release.wait(5)
        return [(10.0, 12.0, 80.0, 24.0, "OCRDONE")]
    return recognize


def test_closing_the_tab_mid_ocr_does_not_crash_or_resurrect_the_document(
        qt_app, tmp_path, monkeypatch):
    """`DocumentView.clear_document` (the Ctrl+W / tab-close path) used to
    call `self._doc.close()` with no regard for an OCR pass still running on
    it. See the module docstring, CRASH 4.
    """
    from ui.main_window import MainWindow

    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(PDFDocument, "recognize_ocr_page",
                        _blocking_ocr_recognition(started, release))

    window = MainWindow()
    window.open_paths([a_scanned_pdf(tmp_path / "scan.pdf")])
    view = window.view

    view.enhance_for_search()
    assert view._ocr_thread is not None, "OCR did not start"
    assert started.wait(5), "the worker never reached the first page"

    # The worker is blocked inside ocr_page for page 0 right now: a genuine
    # mid-OCR moment, not just a requested one. Let it finish that one page
    # shortly after clear_document begins waiting for it.
    threading.Timer(0.05, release.set).start()

    view.clear_document()   # the exact race from the bug report

    assert view._ocr_thread is None, (
        "clear_document returned with the OCR thread unaccounted for; "
        "whatever is left running can still land on self._doc later"
    )
    assert view._doc.doc is None, (
        "OCR finishing after the close silently resurrected the document"
    )
    assert not view.has_document()
    window.close()


def test_teardown_also_waits_for_ocr_before_closing_the_document(
        qt_app, tmp_path, monkeypatch):
    """The window-close path (`MainWindow._teardown_for_quit`) calls
    `DocumentView.teardown()` directly on every view, never
    `clear_document()`. It needs the same guard, or closing a WINDOW (rather
    than just a tab) mid-OCR reopens the same race one call site over.
    """
    from ui.main_window import MainWindow

    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(PDFDocument, "recognize_ocr_page",
                        _blocking_ocr_recognition(started, release))

    window = MainWindow()
    window.open_paths([a_scanned_pdf(tmp_path / "scan2.pdf")])
    view = window.view

    view.enhance_for_search()
    assert started.wait(5), "the worker never reached the first page"
    threading.Timer(0.05, release.set).start()

    view.teardown()   # what MainWindow._teardown_for_quit calls per view

    assert view._ocr_thread is None
    assert view._doc.doc is None
    window.deleteLater()



def _scan_with_pdf_features(path, rotation=0, pages=1):
    """A raster scan plus native text, a vector, a link, markup and an outline."""
    with fitz.open() as original:
        original.new_page(width=450, height=240).insert_text(
            (40, 180), "RASTER TEST", fontsize=45)
        image = original[0].get_pixmap(dpi=250)

    with fitz.open() as doc:
        for _ in range(pages):
            page = doc.new_page(width=550, height=340)
            page.insert_image(fitz.Rect(50, 50, 500, 290), pixmap=image)
            page.set_cropbox(fitz.Rect(50, 50, 500, 290))
            page.insert_text((30, 35), "Digital page number", fontsize=16)
            page.draw_rect(fitz.Rect(20, 55, 420, 195), color=(0, 0, 1))
            page.add_rect_annot(fitz.Rect(20, 200, 130, 225))
            page.insert_link({
                "kind": fitz.LINK_URI, "from": fitz.Rect(140, 200, 200, 225),
                "uri": "https://example.com/",
            })
            page.set_rotation(rotation)
        doc.set_toc([[1, "Scanned sheet", 1]])
        doc.save(path)
    return str(path)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_persistent_ocr_preserves_render_and_pdf_objects(tmp_path, rotation):
    path = _scan_with_pdf_features(tmp_path / "mixed.pdf", rotation)
    live = PDFDocument()
    assert live.open(path)
    page = live.doc[0]
    original_xref = page.xref
    original_streams = set(page.get_contents())
    original_pixels = page.get_pixmap().samples
    original_images = [image[2:4] for image in page.get_images()]
    assert not page.search_for("RASTER TEST")

    words = live.recognize_ocr_page(0)
    assert live.add_ocr_text(0, words)
    page = live.doc[0]
    assert page.xref == original_xref
    assert original_streams.issubset(page.get_contents())
    assert page.get_pixmap().samples == original_pixels
    [hit] = page.search_for("RASTER TEST")
    assert hit.x0 == pytest.approx(44, abs=3)
    assert hit.y0 == pytest.approx(147, abs=3)
    assert len(page.search_for("Digital page number")) == 1
    assert not live.recognize_ocr_page(0), "another OCR pass must not duplicate text"

    saved = tmp_path / "saved.pdf"
    assert live.save(str(saved))
    live.close()
    with fitz.open(saved) as doc:
        page = doc[0]
        assert doc.get_toc() == [[1, "Scanned sheet", 1]]
        assert page.rotation == rotation
        assert page.cropbox == fitz.Rect(50, 50, 500, 290)
        assert page.mediabox == fitz.Rect(0, 0, 550, 340)
        assert page.get_pixmap().samples == original_pixels
        assert [image[2:4] for image in page.get_images()] == original_images
        assert page.get_drawings()
        assert len(list(page.annots())) == 1
        assert [link["uri"] for link in page.get_links()] == ["https://example.com/"]
        assert page.search_for("RASTER TEST") == [hit]


def _wait_for_ocr(qt_app, done):
    deadline = time.monotonic() + 10
    while not done() and time.monotonic() < deadline:
        qt_app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        time.sleep(0.01)
    assert done(), "OCR job did not finish"


def test_only_requested_page_is_enhanced_and_live_overlay_stays_editable(qt_app, tmp_path):
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QColor

    from ui.canvas import RectAnnotationItem
    from ui.main_window import MainWindow

    window = MainWindow()
    window.open_paths([_scan_with_pdf_features(tmp_path / "selected.pdf", pages=2)])
    view = window.view
    live = view.document().doc
    canvas = view._canvas
    rectangle = RectAnnotationItem(QRectF(70, 80, 120, 65), QColor("red"),
                                   QColor("yellow"), 0.5, 0)
    canvas._scene.addItem(rectangle)
    canvas._page_annotations.setdefault(0, []).append(rectangle)

    view.enhance_for_search([1])
    _wait_for_ocr(qt_app, lambda: view._ocr_thread is None)

    assert view.document().doc is live
    assert view.is_dirty()
    assert not live[0].search_for("RASTER TEST")
    assert live[1].search_for("RASTER TEST")
    assert len(list(live[0].annots())) == 1  # only the original external annotation
    assert canvas._page_annotations[0] == [rectangle]
    view.teardown()
    window.deleteLater()


def test_completed_ocr_disposes_input_and_qt_objects(qt_app, tmp_path):
    from PySide6.QtWidgets import QWidget

    live = PDFDocument()
    assert live.open(a_text_pdf(tmp_path / "existing_text.pdf"))
    parent = QWidget()
    before = set(_running_ocr)
    done = []
    for _ in range(3):
        thread, worker = run_ocr_enhance(parent, live, done.append)
        _wait_for_ocr(qt_app, lambda: set(_running_ocr) == before)
        assert worker._source is None
        assert not parent.findChildren(QProgressDialog)
    assert done == [OcrResult(1, skipped=1)] * 3
    live.close()


def test_ocr_cancel_keeps_completed_pages(qt_app, tmp_path, monkeypatch):
    from ui.main_window import MainWindow

    started = threading.Event()
    release = threading.Event()
    calls = []
    status = []

    def recognize(doc, page_num, **kwargs):
        calls.append((page_num, kwargs["language"]))
        started.set()
        assert release.wait(5)
        return [(10.0, 12.0, 80.0, 24.0, "OCRDONE")]

    monkeypatch.setattr(PDFDocument, "recognize_ocr_page", recognize)
    window = MainWindow()
    window.open_paths([a_scanned_pdf(tmp_path / "cancel.pdf")])
    view = window.view
    view.status_message.connect(status.append)
    view.enhance_for_search(language="eng+spa")
    assert started.wait(5)
    dialog = view.findChild(QProgressDialog)
    dialog.canceled.emit()
    release.set()
    _wait_for_ocr(qt_app, lambda: view._ocr_thread is None)
    assert calls == [(0, "eng+spa")]
    assert any("1 enhanced" in line and "1 unchecked" in line and "(stopped)" in line
               for line in status)
    assert view.is_dirty()
    assert view.document().doc[0].search_for("OCRDONE")
    assert not view.document().doc[1].search_for("OCRDONE")
    view.teardown()
    window.deleteLater()


def test_ocr_does_not_apply_to_a_reordered_document(qt_app, tmp_path, monkeypatch):
    from ui.main_window import MainWindow

    started = threading.Event()
    release = threading.Event()
    warnings = []
    monkeypatch.setattr(PDFDocument, "recognize_ocr_page",
                        _blocking_ocr_recognition(started, release))
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[-1]))
    window = MainWindow()
    window.open_paths([a_scanned_pdf(tmp_path / "stale.pdf")])
    view = window.view
    view.enhance_for_search([0])
    assert started.wait(5)
    view._reorder_pages([1, 0], [0])
    release.set()
    _wait_for_ocr(qt_app, lambda: view._ocr_thread is None)
    assert all(not page.search_for("OCRDONE") for page in view.document().doc)
    assert "PDF changed during OCR" in warnings[0]
    view.teardown()
    window.deleteLater()


def test_ocr_preserves_the_encrypted_save_path(qt_app, tmp_path):
    source = _scan_with_pdf_features(tmp_path / "scan.pdf")
    locked = tmp_path / "protected_scan.pdf"
    with fitz.open(source) as pdf:
        pdf.save(locked, encryption=fitz.PDF_ENCRYPT_AES_256,
                 user_pw="test-reader", owner_pw="test-owner")

    from PySide6.QtWidgets import QWidget

    live = PDFDocument()
    assert not live.open(str(locked))
    assert live.unlock("test-owner")
    original = live.doc
    results = []
    parent = QWidget()
    run_ocr_enhance(parent, live, results.append)
    _wait_for_ocr(qt_app, lambda: bool(results))
    assert results == [OcrResult(1, enhanced=1)]
    assert live.doc is original
    assert live.is_encrypted()
    assert live.save_plan().keeps_encryption
    assert live.save()
    live.close()

    with fitz.open(locked) as result:
        assert result.needs_pass
        assert result.authenticate("test-reader")
        assert result[0].search_for("RASTER TEST")



def _language_scan(path, lines):
    with fitz.open() as original:
        page = original.new_page(width=600, height=300)
        for i, text in enumerate(lines):
            page.insert_text((36, 60 + i * 39), text, fontsize=24)
        image = page.get_pixmap(dpi=230)
    with fitz.open() as scanned:
        scanned.new_page(width=600, height=300).insert_image(
            fitz.Rect(0, 0, 600, 300), pixmap=image)
        scanned.save(path)


@pytest.mark.parametrize(("language", "english_lines"), (("spa", []), ("eng+spa", [
    "Maintenance inspection checklist",
    "Verify pressure and voltage before startup",
])))
def test_spanish_and_bilingual_scan_can_be_found_after_save_and_reopen(
        qt_app, tmp_path, monkeypatch, language, english_lines):
    from ui.main_window import MainWindow

    monkeypatch.delenv("TESSDATA_PREFIX", raising=False)
    path = tmp_path / f"{language}.pdf"
    _language_scan(path, [
        "Señalización y recepción",
        "Información técnica de la estación",
        "Rápida identificación de la conexión",
        *english_lines,
    ])
    window = MainWindow()
    window.show()
    window.open_paths([str(path)])
    view = window.view
    try:
        original = view.document().doc[0]
        before = original.get_pixmap().samples
        assert not original.get_text().strip()
        view.enhance_for_search(language=language)
        _wait_for_ocr(qt_app, lambda: view._ocr_thread is None)
        assert view.save_pdf()
        view.clear_document()
        assert view.open_path(str(path))
        assert view.document().doc[0].get_pixmap().samples == before

        view.open_search()
        queries = ["Señalización y recepción", "Información técnica", "Rápida identificación"]
        if english_lines:
            queries.append("Maintenance inspection checklist")
        for term in queries:
            view._search_bar._edit.setText(term)
            view._search_bar._edit.returnPressed.emit()
            _wait_for_ocr(qt_app, lambda: view._search_term == term and bool(view._search_hits))
            assert [page for page, _ in view._search_hits] == [0]
    finally:
        view.teardown()
        window.deleteLater()


def test_language_picker_wires_existing_ocr_action(qt_app, tmp_path, monkeypatch):
    from ui.main_window import MainWindow
    from ui.ocr_dialog import OcrOptionsDialog

    window = MainWindow()
    window.open_paths([a_scanned_pdf(tmp_path / "scope.pdf", pages=3)])
    view = window.view
    calls = []

    def select_options(dialog):
        assert [dialog.languages.itemData(i) for i in range(dialog.languages.count())] == [
            "eng", "spa", "eng+spa",
        ]
        assert [dialog.pages.itemData(i) for i in range(dialog.pages.count())] == [
            [0], [1, 2], None,
        ]
        dialog.languages.setCurrentIndex(2)
        dialog.pages.setCurrentIndex(1)
        return dialog.DialogCode.Accepted

    monkeypatch.setattr(OcrOptionsDialog, "exec", select_options)
    monkeypatch.setattr(view, "selected_page_rows", lambda: [1, 2])
    monkeypatch.setattr(view, "enhance_for_search",
                        lambda pages, *, language: calls.append((pages, language)))
    try:
        window.enhance_for_search()
        assert calls == [([1, 2], "eng+spa")]
    finally:
        view.teardown()
        window.deleteLater()


def test_a_bilingual_scan_requires_both_requested_models(tmp_path, monkeypatch):
    import shutil

    model_dir = tmp_path / "english-only"
    model_dir.mkdir()
    shutil.copyfile(REPO / "assets/tessdata/eng.traineddata", model_dir / "eng.traineddata")
    monkeypatch.setenv("TESSDATA_PREFIX", str(model_dir))
    path = a_scanned_pdf(tmp_path / "no-spanish.pdf")
    worker = OCRWorker(path, language="eng+spa")
    received = []
    worker.finished.connect(received.append)
    worker.run()
    [result] = received
    assert not result.words
    assert not result.skipped
    [(page, reason)] = result.errors
    assert page == -1
    assert "spa.traineddata" in reason
    assert "unset TESSDATA_PREFIX" in reason


def test_retry_processes_only_failed_pages_with_same_language(qt_app, tmp_path, monkeypatch):
    from ui.main_window import MainWindow

    calls = []
    status = []

    def recognize(doc, page_num, *, language, dpi):
        attempt = calls.count((page_num, language))
        calls.append((page_num, language))
        if page_num == 0:
            return []
        if page_num == 1 and not attempt:
            raise RuntimeError("Synthetic page could not be rasterized")
        return [(10.0, 12.0, 140.0, 24.0, "Señalización")]

    def retry(dialog):
        assert "1 enhanced" in dialog.text()
        assert "1 skipped" in dialog.text()
        assert "1 failed" in dialog.text()
        assert "Page 2" in dialog.informativeText()
        next(button for button in dialog.buttons() if button.text() == "Retry failed pages").click()
        return 0

    monkeypatch.setattr(PDFDocument, "recognize_ocr_page", recognize)
    monkeypatch.setattr(QMessageBox, "exec", retry)
    window = MainWindow()
    window.open_paths([a_scanned_pdf(tmp_path / "retry.pdf", pages=3)])
    view = window.view
    view.status_message.connect(status.append)
    try:
        view.enhance_for_search(language="spa")
        _wait_for_ocr(qt_app, lambda: view._ocr_thread is None)
        assert calls == [(0, "spa"), (1, "spa"), (2, "spa"), (1, "spa")]
        assert len(view.document().doc[1].search_for("Señalización")) == 1
        assert len(view.document().doc[2].search_for("Señalización")) == 1
        assert any("1 enhanced" in line and "0 failed" in line for line in status)
    finally:
        view.teardown()
        window.deleteLater()


def test_bundled_ocr_models_match_pinned_release():
    from hashlib import sha256

    expected = {
        "eng": "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2",
        "spa": "6f2e04d02774a18f01bed44b1111f2cd7f3ba7ac9dc4373cd3f898a40ea6b464",
    }
    directory = REPO / "assets/tessdata"
    for language, digest in expected.items():
        assert sha256((directory / f"{language}.traineddata").read_bytes()).hexdigest() == digest
    assert (directory / "LICENSE-APACHE-2.0.txt").is_file()
