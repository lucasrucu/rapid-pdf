"""On-demand OCR. The worker owns a separate PDF and sends back text positions.

MuPDF objects stay in their owning thread. The UI adds the resulting invisible
text to the same open PDF only while its source is still current.
"""

import os
from threading import Event

import fitz

from PySide6.QtCore import QObject, QThread, Qt, Signal, Slot
from PySide6.QtWidgets import QProgressDialog


# A tab can close during the native OCR call. Keep detached workers alive until
# Qt has quit the thread, even if the tab and its result receiver are gone.
_running_ocr = {}


def ocr_file_stamp(path):
    """Identify the on-disk revision before handing it to a worker."""
    if not path:
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


class OCRWorker(QObject):
    progress = Signal(int, int, int)  # completed, total, original page number
    finished = Signal(object)
    page_error = Signal(int, str)

    def __init__(self, source_bytes: bytes | str, language: str = "eng",
                 dpi: int = 150, page_nums: tuple[int, ...] | None = None):
        super().__init__()
        self._source = source_bytes
        self._language = language
        self._dpi = dpi
        self._page_nums = page_nums
        self._cancelled = Event()

    def cancel(self):
        self._cancelled.set()

    @Slot()
    def run(self):
        from core.pdf_document import PDFDocument

        result = []
        private = PDFDocument()
        try:
            source, self._source = self._source, None
            if self._cancelled.is_set():
                return
            if isinstance(source, str):
                private.adopt(fitz.open(source))
            else:
                private.adopt(fitz.open("pdf", source))
            del source
            pages = (range(private.page_count()) if self._page_nums is None
                     else self._page_nums)
            for i, page_num in enumerate(pages):
                if self._cancelled.is_set():
                    break
                self.progress.emit(i, len(pages), page_num)
                try:
                    words = private.recognize_ocr_page(
                        page_num, language=self._language, dpi=self._dpi)
                    if words:
                        result.append((page_num, words))
                except Exception as e:
                    self.page_error.emit(page_num, str(e))
        except Exception as e:
            self.page_error.emit(-1, str(e))
        finally:
            try:
                private.close()
            finally:
                self.finished.emit(result)


class _OcrUiController(QObject):
    def __init__(self, dialog, worker, on_done, doc, can_apply, parent):
        super().__init__(parent)
        self._dialog = dialog
        self._worker = worker
        self._on_done = on_done
        self._doc = doc
        self._original = doc.doc
        self._can_apply = can_apply
        self._cancelled = False
        self._finishing = False
        self._errors = []

    @Slot(int, int, int)
    def on_progress(self, done: int, total: int, page_num: int):
        if self._cancelled or self._finishing:
            return
        self._dialog.setLabelText(f"Checking page {page_num + 1} ({done + 1} of {total})…")
        self._dialog.setValue(done)

    @Slot(int, str)
    def on_page_error(self, page_num: int, message: str):
        self._errors.append((page_num, message))

    @Slot()
    def on_cancel(self):
        if self._finishing:
            return
        self._cancelled = True
        self._worker.cancel()

    @Slot(object)
    def on_worker_finished(self, result):
        self._finishing = True
        count = 0
        if self._doc.doc is self._original and self._can_apply():
            for page_num, words in result:
                try:
                    if self._doc.add_ocr_text(page_num, words):
                        count += 1
                except Exception as e:
                    self._errors.append((page_num, str(e)))
        elif result:
            self._errors.append((-1, "The PDF changed during OCR. Run OCR again on the current version."))
        cancelled = self._cancelled
        self._dialog.close()
        self._dialog.deleteLater()
        self.deleteLater()
        self._on_done(count, cancelled, self._errors)


def shutdown_ocr_workers():
    """Join the remaining detached OCR jobs before Qt exits."""
    jobs = list(_running_ocr.values())
    for _, worker in jobs:
        worker.cancel()
    for thread, _ in jobs:
        thread.wait()


def run_ocr_enhance(parent_widget, doc, on_done, *, page_nums=None,
                    source_path=None, can_apply=None):
    """Start a private OCR job. Return the thread and its cancellation handle."""
    source = source_path if source_path else doc.worker_snapshot_bytes()
    thread = QThread()
    worker = OCRWorker(source, page_nums=page_nums)
    worker.moveToThread(thread)

    total = doc.page_count() if page_nums is None else len(page_nums)
    dialog = QProgressDialog("Preparing OCR…", "Cancel", 0, max(total, 1), parent_widget)
    dialog.setWindowTitle("Enhance for Search (OCR)")
    dialog.setWindowModality(Qt.WindowModality.WindowModal)
    dialog.setMinimumDuration(0)
    dialog.setAutoClose(False)
    dialog.setAutoReset(False)
    dialog.setValue(0)

    controller = _OcrUiController(dialog, worker, on_done, doc,
                                  can_apply or (lambda: True), parent_widget)
    thread.started.connect(worker.run)
    worker.progress.connect(controller.on_progress)
    worker.page_error.connect(controller.on_page_error)
    worker.finished.connect(controller.on_worker_finished)
    worker.finished.connect(thread.quit, Qt.ConnectionType.DirectConnection)
    thread.finished.connect(worker.deleteLater)
    thread.finished.connect(thread.deleteLater)
    dialog.canceled.connect(controller.on_cancel)

    job_id = id(thread)
    _running_ocr[job_id] = (thread, worker)
    thread.destroyed.connect(lambda: _running_ocr.pop(job_id, None))
    dialog.show()
    thread.start()
    return thread, worker
