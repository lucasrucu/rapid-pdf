"""Refine the editor viewport with one clipped raster at a time."""

from collections import deque
import json
from math import sqrt
from pathlib import Path
import sys
from time import perf_counter

import fitz
from PySide6.QtCore import QEvent, QObject, QProcess, QRectF, QTimer, Qt, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QGraphicsPixmapItem

from core.page_detail_worker import DETAIL_WORKER_ARG, TILE_EDGE, TILE_REPLY


DETAIL_MAX_PIXELS = 4_000_000
DETAIL_SETTLE_MS = 140


class PageBackgroundItem(QGraphicsPixmapItem):
    """Base page plus sharp tiles when painted into the editor viewport."""

    def __init__(self, pixmap, viewport):
        super().__init__(pixmap)
        self._viewport = viewport
        self._detail_document = None
        self._detail_revision = None
        self.detail_tiles = []

    def clear_detail(self):
        if self.detail_tiles:
            self.detail_tiles.clear()
            self.update()
        self._detail_document = None
        self._detail_revision = None

    def add_detail(self, doc, rect, pixmap):
        self._detail_document = doc
        self._detail_revision = doc.render_revision
        self.detail_tiles.append((rect, pixmap))
        self.update(rect)

    def paint(self, painter, option, widget=None):
        super().paint(painter, option, widget)
        # QGraphicsScene.render passes no widget. Thumbnails keep using the
        # base pixmap even when the editor has viewport-specific detail tiles.
        if (widget is not self._viewport or not self.detail_tiles
                or self._detail_document.render_revision != self._detail_revision):
            return
        painter.save()
        painter.setClipRect(self.boundingRect(), Qt.ClipOperation.IntersectClip)
        for rect, pixmap in self.detail_tiles:
            painter.drawPixmap(rect, pixmap, QRectF(pixmap.rect()))
        painter.restore()


class DetailProcess(QObject):
    """Binary raster pipe with at most one request queued or in flight."""

    tile_ready = Signal(object)

    def __init__(self, parent):
        super().__init__(parent)
        self._process = None
        self._pending = None
        self._data = bytearray()
        self.busy = False

    def request(self, command, snapshot):
        self.busy = True
        self._pending = (json.dumps(command).encode("utf-8") + b"\n", snapshot)
        process = self._process
        if process is not None:
            self._send(process)
            return

        process = self._process = QProcess(self)
        process.setWorkingDirectory(str(Path(__file__).resolve().parents[1]))
        process.started.connect(lambda: self._send(process))
        process.readyReadStandardOutput.connect(lambda: self._read(process))
        process.readyReadStandardError.connect(process.readAllStandardError)
        process.finished.connect(lambda: self._failed(process))
        process.errorOccurred.connect(lambda: self._failed(process))
        if getattr(sys, "frozen", False):
            process.start(sys.executable, [DETAIL_WORKER_ARG])
        else:
            process.start(sys.executable, ["-m", "core.page_detail_worker"])

    def _send(self, process):
        if process is not self._process or self._pending is None:
            return
        header, snapshot = self._pending
        self._pending = None
        process.write(header)
        if snapshot:
            process.write(snapshot)

    def _read(self, process):
        if process is not self._process:
            return
        self._data.extend(bytes(process.readAllStandardOutput()))
        if len(self._data) < TILE_REPLY.size:
            return
        x, y, width, height, stride, setup_ms, raster_ms = TILE_REPLY.unpack_from(self._data)
        if not (0 < width <= TILE_EDGE + 2 and 0 < height <= TILE_EDGE + 2 and stride == width * 3):
            self._failed(process)
            return
        size = TILE_REPLY.size + stride * height
        if len(self._data) < size:
            return
        samples = bytes(self._data[TILE_REPLY.size:size])
        self._data.clear()
        image = QImage(samples, width, height, stride, QImage.Format.Format_RGB888)
        pixmap = QPixmap.fromImage(image)
        self.busy = False
        self.tile_ready.emit((fitz.IRect(x, y, x + width, y + height), pixmap, setup_ms, raster_ms))

    def _failed(self, process):
        if process is self._process:
            self.stop()
            self.tile_ready.emit(None)

    def stop(self):
        process, self._process = self._process, None
        self._pending = None
        self._data.clear()
        self.busy = False
        if process is None:
            return
        if process.state() == QProcess.ProcessState.NotRunning:
            process.deleteLater()
        else:
            process.finished.connect(process.deleteLater)
            process.kill()


class ViewportDetail(QObject):
    def __init__(self, canvas):
        super().__init__(canvas)
        self._canvas = canvas
        self._tiles = deque()
        self._request = None
        self._source_key = None
        self._in_flight = None
        self._scale = 0.0
        self._placed_pixels = 0
        self.render_times_ms = []
        self.source_times_ms = []
        self.snapshot_time_ms = 0.0
        self._worker = DetailProcess(self)
        self._worker.tile_ready.connect(self._tile_ready)
        self._settle_timer = QTimer(self)
        self._settle_timer.setSingleShot(True)
        self._settle_timer.timeout.connect(self._start)
        self._tile_timer = QTimer(self)
        self._tile_timer.setSingleShot(True)
        self._tile_timer.timeout.connect(self._render_next)
        canvas.installEventFilter(self)
        canvas.zoom_changed.connect(self.viewport_changed)
        canvas.horizontalScrollBar().valueChanged.connect(self.viewport_changed)
        canvas.verticalScrollBar().valueChanged.connect(self.viewport_changed)

    @property
    def busy(self):
        return self._settle_timer.isActive() or self._tile_timer.isActive() or self._worker.busy

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Hide:
            self.reset()
        elif event.type() == QEvent.Type.Show:
            self.viewport_changed()
        return False

    def reset(self, *, keep_source=False):
        self._settle_timer.stop()
        self._tile_timer.stop()
        self._request = None
        self._tiles.clear()
        self.render_times_ms.clear()
        self.source_times_ms.clear()
        self.snapshot_time_ms = 0.0
        if self._canvas._bg_item is not None:
            self._canvas._bg_item.clear_detail()
        if not keep_source:
            self._source_key = None
            self._in_flight = None
            self._worker.stop()

    def viewport_changed(self):
        self.reset(keep_source=True)
        if self._canvas.isVisible() and self._canvas._bg_item is not None:
            self._settle_timer.start(DETAIL_SETTLE_MS)

    def _viewport_key(self):
        canvas = self._canvas
        doc = canvas._doc
        if (not canvas.isVisible() or canvas._bg_item is None
                or canvas._pending_page is not None or doc is None or not doc.is_open()):
            return None
        return (doc, doc.render_revision, canvas.current_page(), canvas.viewportTransform(),
                canvas.viewport().size(), canvas.viewport().devicePixelRatioF())

    def _start(self):
        key = self._viewport_key()
        if key is None:
            return
        canvas = self._canvas
        # A gesture can still be active even while the scrollbars stand still.
        if canvas._settle_timer.isActive():
            self._settle_timer.start(max(1, canvas._settle_timer.remainingTime() + 1))
            return
        scene_scale = canvas.raster_scale()
        shown = canvas.mapToScene(canvas.viewport().rect()).boundingRect()
        visible = shown.intersected(canvas.sceneRect())
        if not visible.isValid():
            return

        clip = fitz.Rect(visible.left(), visible.top(), visible.right(), visible.bottom()) / scene_scale
        raster_scale = canvas._bg_item.pixmap().width() * scene_scale / canvas.sceneRect().width()
        target = canvas.view_scale() * scene_scale * key[-1]
        # Keep enough headroom for the rounded edges of the viewport and tiles.
        allowed = sqrt((DETAIL_MAX_PIXELS * 0.98) / clip.get_area())
        self._scale = min(target, allowed)
        if self._scale <= raster_scale * 1.15:
            self.reset()
            return

        visible_pixels = (clip * self._scale).irect
        centre_x = (visible_pixels.x0 + visible_pixels.x1) / 2
        centre_y = (visible_pixels.y0 + visible_pixels.y1) / 2
        clips = [
            fitz.IRect(x, y, min(x + TILE_EDGE, visible_pixels.x1), min(y + TILE_EDGE, visible_pixels.y1))
            for y in range(visible_pixels.y0, visible_pixels.y1, TILE_EDGE)
            for x in range(visible_pixels.x0, visible_pixels.x1, TILE_EDGE)
        ]
        clips.sort(key=lambda rect: ((rect.x0 + rect.x1) / 2 - centre_x) ** 2
                                    + ((rect.y0 + rect.y1) / 2 - centre_y) ** 2)
        self._tiles = deque(clips)
        self._request = key
        self._placed_pixels = 0
        self._tile_timer.start(0)

    def _render_next(self):
        key = self._viewport_key()
        if key is None or key != self._request:
            self.reset()
            return
        if self._worker.busy or not self._tiles:
            return
        canvas = self._canvas
        if canvas._settle_timer.isActive():
            self._tile_timer.start(max(1, canvas._settle_timer.remainingTime() + 1))
            return
        doc, _, page_num = key[:3]
        command = {"scale": self._scale, "pixels": tuple(self._tiles.popleft())}
        snapshot = b""
        if self._source_key != key[:3]:
            try:
                start = perf_counter()
                source, snapshot = doc.detail_worker_source(page_num)
                self.snapshot_time_ms = (perf_counter() - start) * 1000
            except (RuntimeError, ValueError, IndexError):
                self.reset()
                return
            self._source_key = key[:3]
            command.update(source)
        self._in_flight = key
        self._worker.request(command, snapshot)

    def _tile_ready(self, result):
        key = self._in_flight
        self._in_flight = None
        if result is None:
            self.reset()
            return
        if key is not None and key == self._request == self._viewport_key():
            bounds, pixmap, setup_ms, raster_ms = result
            self.source_times_ms.append(setup_ms)
            self.render_times_ms.append(raster_ms)
            pixels = pixmap.width() * pixmap.height()
            if pixels and self._placed_pixels + pixels <= DETAIL_MAX_PIXELS:
                canvas = self._canvas
                scene = fitz.Rect(bounds) * (canvas.raster_scale() / self._scale)
                local = canvas._bg_item.mapRectFromScene(
                    QRectF(scene.x0, scene.y0, scene.width, scene.height))
                canvas._bg_item.add_detail(key[0], local, pixmap)
                self._placed_pixels += pixels
        if self._tiles and self._placed_pixels < DETAIL_MAX_PIXELS:
            self._tile_timer.start(0)
