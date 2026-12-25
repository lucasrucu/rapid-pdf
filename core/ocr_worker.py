"""On-demand OCR. The worker owns a separate PDF and sends back text positions.

MuPDF objects stay in their owning thread. The UI adds the resulting invisible
text to the same open PDF only while its source is still current.
"""

import os
from dataclasses import dataclass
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


OCR_LANGUAGES = {
    "eng": "English",
    "spa": "Spanish",
    "eng+spa": "English and Spanish",
}


@dataclass(frozen=True)
class OcrScan:
    words: list
    skipped: int
    errors: list
    cancelled: bool


@dataclass(frozen=True)
class OcrResult:
    requested: int
    enhanced: int = 0
    skipped: int = 0
    errors: tuple = ()
    cancelled: bool = False
    stale: bool = False

    @property
    def failed_pages(self) -> tuple[int, ...]:
        return tuple(page for page, _ in self.errors if page >= 0)

    @property
    def unchecked(self) -> int:
        return self.requested - self.enhanced - self.skipped - len(self.failed_pages)


class OCRWorker(QObject):
    progress = Signal(int, int, int)  # completed, total, original page number
    finished = Signal(object)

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
        from core.pdf_document import OcrLanguageDataError, PDFDocument

        recognized = []
        skipped = 0
        errors = []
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
                        recognized.append((page_num, words))
                    else:
                        skipped += 1
                except OcrLanguageDataError:
                    raise
                except Exception as e:
                    errors.append((page_num, str(e)))
        except Exception as e:
            errors.append((-1, str(e)))
        finally:
            try:
                private.close()
            finally:
                self.finished.emit(OcrScan(recognized, skipped, errors,
                                           self._cancelled.is_set()))


class _OcrUiController(QObject):
    def __init__(self, dialog, worker, on_done, doc, can_apply, total, parent):
        super().__init__(parent)
        self._dialog = dialog
        self._worker = worker
        self._on_done = on_done
        self._doc = doc
        self._original = doc.doc
        self._can_apply = can_apply
        self._total = total
        self._cancelled = False
        self._finishing = False

    @Slot(int, int, int)
    def on_progress(self, done: int, total: int, page_num: int):
        if self._cancelled or self._finishing:
            return
        self._dialog.setLabelText(f"Checking page {page_num + 1} ({done + 1} of {total})…")
        self._dialog.setValue(done)

    @Slot()
    def on_cancel(self):
        if self._finishing:
            return
        self._cancelled = True
        self._worker.cancel()

    @Slot(object)
    def on_worker_finished(self, scan: OcrScan):
        self._finishing = True
        cancelled = self._cancelled or scan.cancelled
        if self._doc.doc is not self._original or not self._can_apply():
            result = OcrResult(self._total, cancelled=cancelled, stale=True)
        else:
            enhanced, skipped = 0, scan.skipped
            errors = list(scan.errors)
            for page_num, words in scan.words:
                try:
                    if self._doc.add_ocr_text(page_num, words):
                        enhanced += 1
                    else:
                        skipped += 1
                except Exception as error:
                    errors.append((page_num, str(error)))
            result = OcrResult(self._total, enhanced, skipped, tuple(errors), cancelled)
        self._dialog.close()
        self._dialog.deleteLater()
        self.deleteLater()
        self._on_done(result)


def shutdown_ocr_workers():
    """Join the remaining detached OCR jobs before Qt exits."""
    jobs = list(_running_ocr.values())
    for _, worker in jobs:
        worker.cancel()
    for thread, _ in jobs:
        thread.wait()


def run_ocr_enhance(parent_widget, doc, on_done, *, page_nums=None,
                    language="eng", source_path=None, can_apply=None):
    """Start a private OCR job. Return the thread and its cancellation handle."""
    source = source_path if source_path else doc.worker_snapshot_bytes()
    thread = QThread()
    worker = OCRWorker(source, language=language, page_nums=page_nums)
    worker.moveToThread(thread)

    total = doc.page_count() if page_nums is None else len(page_nums)
    dialog = QProgressDialog("Preparing OCR…", "Cancel", 0, max(total, 1), parent_widget)
    dialog.setWindowTitle(f"OCR · {OCR_LANGUAGES.get(language, language)}")
    dialog.setWindowModality(Qt.WindowModality.WindowModal)
    dialog.setMinimumDuration(0)
    dialog.setAutoClose(False)
    dialog.setAutoReset(False)
    dialog.setValue(0)

    controller = _OcrUiController(dialog, worker, on_done, doc,
                                  can_apply or (lambda: True), total, parent_widget)
    thread.started.connect(worker.run)
    worker.progress.connect(controller.on_progress)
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
