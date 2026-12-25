from math import copysign
from typing import NamedTuple

import fitz
from PySide6.QtWidgets import (
    QGraphicsView, QGraphicsScene, QGraphicsRectItem, QGraphicsLineItem,
    QGraphicsPixmapItem, QGraphicsTextItem, QGraphicsItem, QMenu,
    QInputDialog, QStyle, QApplication, QToolTip,
)
from PySide6.QtCore import (
    Qt, QRectF, QRect, QPointF, QLineF, Signal, QBuffer, QIODevice, QTimer,
    QElapsedTimer,
)
from PySide6.QtGui import (
    QPen, QBrush, QColor, QCursor, QPainter, QFont, QPixmap, QTransform,
    QPainterPath, QPainterPathStroker,
    QUndoStack, QUndoCommand,
)

from core.markup_presets import normalize_preset, preset_family
from core.render_scale import RENDER_SCALE_LADDER
from ui.navigation import Destination, ViewPosition
from ui.page_detail import PageBackgroundItem, ViewportDetail
from ui.theme import LIGHT
from ui.scrolling import (
    TRACKPAD_NOTCH_PX, WHEEL_NOTCH, scroll_area_by_pixels, wheel_pixels,
)

HANDLE_SIZE = 8

# Font size floor and ceiling, matched to the toolbar's own combo (ui/toolbar.py
# clamps typed sizes to the same pair). Dragging a text label's corner scales the
# font, so it has to stop where the box would.
MIN_FONT_SIZE = 4
MAX_FONT_SIZE = 144
LABEL_INSET_POINTS = 3

# Search hits are the accent at two strengths: the hit you are on is a solid
# wash with an accent outline, the rest are a hint. Both used to be raw RGB,
# and the weaker one was a yellow that appeared in no palette at all.
_HIT_CURRENT_ALPHA = 120
_HIT_ALPHA = 60

# Selected page text is the same accent wash, pitched between the two search
# strengths: stronger than the "there are other hits" hint, weaker than the hit
# you are standing on, because a text selection is a thing you made rather than
# a thing the app found for you.
_TEXT_SELECTION_ALPHA = 90
# How far outside a word's box a click still counts as landing on it. Word boxes
# are tight around the glyphs, and without a little slack the gap between two
# characters of a tag number reads as empty page.
TEXT_HIT_SLOP = 2.0
# Words are bucketed into horizontal bands for hit-testing, because the hover
# cursor asks "is there a word here?" on every mouse move and a P&ID carries
# thousands. Band height is the mean word height, floored here so a page of
# hairline text cannot produce a bucket per pixel.
_TEXT_BAND_MIN = 8.0
# A press this soon after a double-click, and this close to it in VIEWPORT
# pixels, is the third click of a triple. Qt has no triple-click event, so the
# count is kept by hand. Viewport pixels, not scene units, so the tolerance does
# not shrink as you zoom in.
TRIPLE_CLICK_SLOP_PX = 4
# Said when somebody asks for a word on a page that has no text layer. Most of
# what lands in this app is scanned drawings, so "nothing happened" is the wrong
# answer: the app has OCR on the File menu and this is where you learn that.
NO_TEXT_LAYER_HINT = ("No selectable text on this page.\n"
                      "It looks like a scan: try File > OCR This Page.")


class PageWord(NamedTuple):
    """One word of the current page, already mapped into scene coordinates.

    `rect` is in scene units (rendered pixels), NOT the PDF points PyMuPDF hands
    back; see PDFCanvas._text_matrix for the transform and why it is not just a
    multiply. block/line/index are PyMuPDF's own reading-order numbering, kept
    so a selection can be split back into lines when it is copied.
    """
    rect: QRectF
    text: str
    block: int
    line: int
    index: int

# Rapid page switches coalesce within this window, so only the page you land on
# pays for a full fitz render (fast-scroll, render-on-land).
PAGE_RENDER_DEBOUNCE_MS = 80
# After motion stops for this long, smooth scaling is restored and the page is
# repainted crisply.
SETTLE_MS = 140
# Minimum drag distance (scene units) before a press over an embedded image lifts
# it, kept well above double-click jitter so a click/double-click never lifts.
LIFT_DRAG_THRESHOLD = 8
# How close to a scrollbar end still counts as "nothing left to scroll" when
# deciding whether to turn the page. A fractional view transform can leave the
# bar a pixel short of its maximum, and without a little slack the last press or
# wheel tick before a page turn does nothing at all.
_SCROLL_EDGE_TOLERANCE_PX = 2
# Arrow keys that turn a page once their axis has no scroll left: forward (+1)
# on Down/Right, back (-1) on Up/Left. Mirrors the wheel, which turns forward
# scrolling past the bottom and back past the top.
_PAGE_TURN_ARROWS = {
    Qt.Key.Key_Down: 1,
    Qt.Key.Key_Right: 1,
    Qt.Key.Key_Up: -1,
    Qt.Key.Key_Left: -1,
}
# How much the view scales for one notch of Ctrl+wheel. Applied as a power of
# how many notches the event is worth, so a mouse click is still exactly this
# and a trackpad's small deltas zoom smoothly instead of a whole step each.
_ZOOM_PER_NOTCH = 1.15
# Fit-width / fit-height leave a sliver rather than running the page edge into
# the viewport edge. Fit-page keeps its own, looser 0.90 (padding on both axes).
_FIT_AXIS_PADDING = 0.98


# ---------------------------------------------------------------------------
# Shared base
# ---------------------------------------------------------------------------

class AnnotationBase:
    """Common interface mixed into every annotation item class."""
    page_num: int = 0
    ann_type: str = ""
    text: str = ""

    # Selection chrome, shared by every item class. Set on the base by
    # PDFCanvas.apply_palette so the canvas speaks the same selection language
    # as the panels instead of the Windows blue it used to hardcode. The fill
    # stays white because handles sit on the page, which is white in both
    # themes. The LIGHT default only covers the moment before the first
    # apply_palette lands.
    handle_color: QColor = QColor(LIGHT.accent)
    handle_fill: QColor = QColor("#FFFFFF")

    def to_annotation_dict(self, zoom: float) -> dict:
        raise NotImplementedError

    def clone(self) -> "AnnotationBase":
        raise NotImplementedError

    def set_color(self, c: QColor): pass
    def set_stroke_color(self, c: QColor): self.set_color(c)
    def set_fill_color(self, c: QColor): pass
    def set_opacity(self, o: float): pass

    def preview_opacity(self, opacity):
        self._preview_opacity = opacity
        self._apply_style()
        self.update()

    def paint_opacity(self):
        preview = getattr(self, "_preview_opacity", None)
        return self._opacity if preview is None else preview

    def set_fill(self, enabled: bool, color: QColor): pass
    def set_line_width(self, w: float): pass
    def set_font_size(self, size: int): pass
    def set_font_color(self, c: QColor): pass


# ---------------------------------------------------------------------------
# Rect-based items
# ---------------------------------------------------------------------------

def _annotation_font(size_points: int, raster_scale: float) -> QFont:
    # The graphics scene uses rendered pixels. Keep the selected physical size
    # when different pages or preferences use different raster resolutions.
    font = QFont("Arial")
    font.setPixelSize(max(1, round(size_points * raster_scale)))
    return font


class AnnotationItem(QGraphicsRectItem, AnnotationBase):
    """Base for rectangle-shaped annotation canvas items."""

    def __init__(self, rect: QRectF, page_num: int, ann_type: str):
        super().__init__(rect)
        self.page_num = page_num
        self.ann_type = ann_type
        self.text = ""
        self._font_size = 12
        self._font_color = QColor(0, 0, 0)
        self._raster_scale = 1.0
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
        self.setAcceptHoverEvents(True)

    def set_font_size(self, size: int):
        self._font_size = size
        self.update()

    def set_font_color(self, c: QColor):
        self._font_color = QColor(c)
        self.update()

    def boundingRect(self) -> QRectF:
        # Expand generously so zoom-scaled handles (which grow in scene coords when
        # zoomed out) are never clipped. HANDLE_SIZE * 3 covers zoom down to ~0.33x.
        extra = HANDLE_SIZE * 3
        return super().boundingRect().adjusted(-extra, -extra, extra, extra)

    def scene_rect(self) -> QRectF:
        r = self.rect()
        tl = self.mapToScene(r.topLeft())
        br = self.mapToScene(r.bottomRight())
        return QRectF(tl, br).normalized()

    def to_annotation_dict(self, zoom: float) -> dict:
        r = self.scene_rect()
        fitz_rect = fitz.Rect(
            r.x() / zoom, r.y() / zoom,
            r.right() / zoom, r.bottom() / zoom,
        )
        d = {"type": self.ann_type, "fitz_rect": fitz_rect}
        if self.text:
            d["text"] = self.text
            d["font_size"] = self._font_size
            d["text_inset"] = LABEL_INSET_POINTS
            fc = self._font_color
            d["font_color"] = (fc.redF(), fc.greenF(), fc.blueF())
        return d

    def clone(self) -> "AnnotationItem":
        raise NotImplementedError

    def paint(self, painter: QPainter, option, widget=None):
        saved = option.state
        option.state = option.state & ~QStyle.StateFlag.State_Selected
        super().paint(painter, option, widget)
        option.state = saved
        if self.isSelected():
            self._draw_handles(painter)
        if self.text:
            self._draw_text(painter)

    def _draw_handles(self, painter: QPainter):
        r = self.rect()
        cx, cy = r.center().x(), r.center().y()
        # Keep handle size constant in screen pixels regardless of zoom level.
        m11 = painter.worldTransform().m11()
        hs = HANDLE_SIZE / m11 if m11 > 0 else HANDLE_SIZE
        corners = [
            (r.left(), r.top()), (cx, r.top()), (r.right(), r.top()),
            (r.right(), cy), (r.right(), r.bottom()), (cx, r.bottom()),
            (r.left(), r.bottom()), (r.left(), cy),
        ]
        painter.save()
        pen_w = 1.0 / m11 if m11 > 0 else 1.0
        painter.setPen(QPen(self.handle_color, pen_w))
        painter.setBrush(QBrush(self.handle_fill))
        for x, y in corners:
            painter.drawRect(QRectF(x - hs / 2, y - hs / 2, hs, hs))
        painter.restore()

    def _draw_text(self, painter: QPainter):
        r = self.rect()
        inset = LABEL_INSET_POINTS * self._raster_scale
        inner = r.adjusted(inset, inset, -inset, -inset)
        if inner.isEmpty():
            return
        painter.save()
        painter.setFont(_annotation_font(self._font_size, self._raster_scale))
        painter.setPen(QPen(self._font_color))
        painter.drawText(
            inner,
            Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
            self.text,
        )
        painter.restore()


class HighlightItem(AnnotationItem):
    def __init__(self, rect: QRectF, color: QColor, opacity: float, page_num: int):
        super().__init__(rect, page_num, "highlight")
        self._color = QColor(color)
        self._opacity = opacity
        self._apply_style()

    def _apply_style(self):
        c = QColor(self._color)
        c.setAlphaF(self.paint_opacity())
        self.setPen(QPen(Qt.PenStyle.NoPen))
        self.setBrush(QBrush(c))

    def set_color(self, c: QColor):
        self._color = QColor(c)
        self._apply_style()
        self.update()

    def set_opacity(self, o: float):
        self._opacity = o
        self._apply_style()
        self.update()

    def to_annotation_dict(self, zoom: float) -> dict:
        d = super().to_annotation_dict(zoom)
        c = self._color
        d["color"] = (c.redF(), c.greenF(), c.blueF())
        d["opacity"] = self._opacity
        return d

    def clone(self) -> "HighlightItem":
        item = HighlightItem(self.rect(), self._color, self._opacity, self.page_num)
        item.setPos(self.pos())
        item.text = self.text
        item._font_size = self._font_size
        item._font_color = QColor(self._font_color)
        item._raster_scale = self._raster_scale
        return item


class TextHighlightItem(HighlightItem):
    """One native highlight over multiple selected lines of page text."""

    def __init__(self, quads, color: QColor, opacity: float, page_num: int):
        super().__init__(QRectF(), color, opacity, page_num)
        self.ann_type = "text_highlight"
        self._quad_path = QPainterPath()
        self.set_quads(quads)

    def set_quads(self, quads):
        self.quads = tuple(tuple(QPointF(point) for point in quad) for quad in quads)
        path = QPainterPath()
        path.setFillRule(Qt.FillRule.WindingFill)
        for ul, ur, ll, lr in self.quads:
            path.moveTo(ul)
            for point in (ur, lr, ll):
                path.lineTo(point)
            path.closeSubpath()
        self.setRect(path.boundingRect())
        self._quad_path = path
        self.update()

    def shape(self):
        return QPainterPath(self._quad_path)

    def paint(self, painter, option, widget=None):
        painter.save()
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Multiply)
        painter.fillPath(self._quad_path, self.brush())
        painter.restore()
        if self.isSelected():
            painter.save()
            pen = QPen(self.handle_color, 0, Qt.PenStyle.DashLine)
            painter.strokePath(self._quad_path, pen)
            painter.restore()

    def to_annotation_dict(self, zoom: float) -> dict:
        data = super().to_annotation_dict(zoom)
        data["type"] = "highlight"
        data["quads"] = []
        for quad in self.quads:
            points = [self.mapToScene(point) / zoom for point in quad]
            data["quads"].append(fitz.Quad([fitz.Point(point.x(), point.y()) for point in points]))
        return data

    def clone(self):
        item = TextHighlightItem(self.quads, self._color, self._opacity, self.page_num)
        item.setPos(self.pos())
        item.text = self.text
        item._font_size = self._font_size
        item._font_color = QColor(self._font_color)
        return item


class RectAnnotationItem(AnnotationItem):
    def __init__(self, rect: QRectF, stroke_color: QColor, fill_color: QColor | None,
                 opacity: float, page_num: int, line_width: float = 2.0,
                 raster_scale: float = 1.0):
        super().__init__(rect, page_num, "rect")
        self._stroke = QColor(stroke_color)
        self._fill = QColor(fill_color) if fill_color else None
        self._opacity = opacity
        self._line_width = line_width
        self._raster_scale = raster_scale
        self._apply_style()

    def _apply_style(self):
        borderless = self._line_width <= 0
        if borderless:
            self.setPen(QPen(Qt.PenStyle.NoPen))
        else:
            pen_c = QColor(self._stroke)
            pen_c.setAlphaF(self.paint_opacity())
            self.setPen(QPen(pen_c, self._line_width * self._raster_scale))
        if self._fill:
            fill_c = QColor(self._fill)
            fill_c.setAlphaF(self.paint_opacity())
            self.setBrush(QBrush(fill_c))
        else:
            self.setBrush(QBrush(Qt.BrushStyle.NoBrush))

    def set_color(self, c: QColor):
        self._stroke = QColor(c)
        if self._fill:
            self._fill = QColor(c)
        self._apply_style()
        self.update()

    def set_stroke_color(self, c: QColor):
        """Recolor just the outline, leaving any fill untouched."""
        self._stroke = QColor(c)
        self._apply_style()
        self.update()

    def set_fill_color(self, c: QColor):
        """Set (and enable) the fill color, leaving the outline untouched."""
        self._fill = QColor(c)
        self._apply_style()
        self.update()

    def set_opacity(self, o: float):
        self._opacity = o
        self._apply_style()
        self.update()

    def set_fill(self, enabled: bool, color: QColor):
        self._fill = QColor(color) if enabled else None
        self._apply_style()
        self.update()

    def set_line_width(self, w: float):
        self._line_width = w
        self._apply_style()
        self.update()

    def to_annotation_dict(self, zoom: float) -> dict:
        d = super().to_annotation_dict(zoom)
        sc = self._stroke
        d["stroke_color"] = (sc.redF(), sc.greenF(), sc.blueF())
        if self._fill:
            fc = self._fill
            d["fill_color"] = (fc.redF(), fc.greenF(), fc.blueF())
        d["opacity"] = self._opacity
        d["line_width"] = self._line_width
        return d

    def clone(self) -> "RectAnnotationItem":
        item = RectAnnotationItem(
            self.rect(), self._stroke, self._fill,
            self._opacity, self.page_num, self._line_width, self._raster_scale,
        )
        item.setPos(self.pos())
        item.text = self.text
        item._font_size = self._font_size
        item._font_color = QColor(self._font_color)
        return item


class ImageAnnotationItem(AnnotationItem):
    """Clipboard image rendered inside a resizable rect."""

    def __init__(self, pixmap: QPixmap, image_bytes: bytes, rect: QRectF, page_num: int):
        super().__init__(rect, page_num, "image")
        self._pixmap = pixmap
        self._image_bytes = image_bytes

    def paint(self, painter: QPainter, option, widget=None):
        painter.drawPixmap(self.rect().toRect(), self._pixmap)
        if self.isSelected():
            painter.save()
            painter.setPen(QPen(self.handle_color, 1))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(self.rect())
            painter.restore()
            self._draw_handles(painter)

    def to_annotation_dict(self, zoom: float) -> dict:
        d = super().to_annotation_dict(zoom)
        d["image_bytes"] = self._image_bytes
        return d

    def clone(self) -> "ImageAnnotationItem":
        item = ImageAnnotationItem(self._pixmap, self._image_bytes, self.rect(), self.page_num)
        item.setPos(self.pos())
        return item


# ---------------------------------------------------------------------------
# Line item
# ---------------------------------------------------------------------------

class LineAnnotationItem(QGraphicsLineItem, AnnotationBase):
    """A straight line annotation."""

    def __init__(self, line: QLineF, color: QColor, opacity: float,
                 page_num: int, line_width: float = 2.0, raster_scale: float = 1.0):
        super().__init__(line)
        self.page_num = page_num
        self.ann_type = "line"
        self.text = ""
        self._color = QColor(color)
        self._opacity = opacity
        self._line_width = line_width
        self._raster_scale = raster_scale
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
        self.setAcceptHoverEvents(True)
        self._apply_style()

    def boundingRect(self) -> QRectF:
        extra = HANDLE_SIZE * 3
        return super().boundingRect().adjusted(-extra, -extra, extra, extra)

    def _apply_style(self):
        c = QColor(self._color)
        c.setAlphaF(self.paint_opacity())
        self.setPen(QPen(c, self._line_width * self._raster_scale, Qt.PenStyle.SolidLine,
                         Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))

    def set_color(self, c: QColor):
        self._color = QColor(c)
        self._apply_style()
        self.update()

    def set_opacity(self, o: float):
        self._opacity = o
        self._apply_style()
        self.update()

    def set_line_width(self, w: float):
        self._line_width = w
        self._apply_style()
        self.update()

    def to_annotation_dict(self, zoom: float) -> dict:
        ln = self.line()
        p1 = self.mapToScene(ln.p1())
        p2 = self.mapToScene(ln.p2())
        return {
            "type": self.ann_type,
            "p1": fitz.Point(p1.x() / zoom, p1.y() / zoom),
            "p2": fitz.Point(p2.x() / zoom, p2.y() / zoom),
            "color": (self._color.redF(), self._color.greenF(), self._color.blueF()),
            "opacity": self._opacity,
            "line_width": self._line_width,
        }

    def clone(self) -> "LineAnnotationItem":
        item = type(self)(
            self.line(), self._color, self._opacity, self.page_num,
            self._line_width, self._raster_scale,
        )
        item.setPos(self.pos())
        return item

    def paint(self, painter: QPainter, option, widget=None):
        saved = option.state
        option.state = option.state & ~QStyle.StateFlag.State_Selected
        super().paint(painter, option, widget)
        option.state = saved
        if self.isSelected():
            ln = self.line()
            m11 = painter.worldTransform().m11()
            hs = HANDLE_SIZE / m11 if m11 > 0 else HANDLE_SIZE
            painter.save()
            pen_w = 1.0 / m11 if m11 > 0 else 1.0
            painter.setPen(QPen(self.handle_color, pen_w))
            painter.setBrush(QBrush(self.handle_fill))
            for pt in [ln.p1(), ln.p2()]:
                painter.drawRect(QRectF(pt.x() - hs / 2, pt.y() - hs / 2, hs, hs))
            painter.restore()


class ArrowAnnotationItem(LineAnnotationItem):
    """A line whose second endpoint carries an open arrowhead."""

    def __init__(self, line, color, opacity, page_num, line_width=2.0, raster_scale=1.0):
        super().__init__(line, color, opacity, page_num, line_width, raster_scale)
        self.ann_type = "arrow"

    def _arrowhead(self) -> QPainterPath:
        line = self.line()
        length = line.length()
        path = QPainterPath()
        if length <= 0:
            return path
        direction = (line.p2() - line.p1()) / length
        across = QPointF(-direction.y(), direction.x())
        size = min(length / 2, max(7, 3 * self._line_width) * self._raster_scale)
        tip = line.p2()
        center = tip - direction * size
        path.moveTo(center + across * size * 0.5)
        path.lineTo(tip)
        path.lineTo(center - across * size * 0.5)
        return path

    def boundingRect(self):
        bounds = super().boundingRect()
        head = self._arrowhead()
        if head.isEmpty():
            return bounds
        margin = self.pen().widthF()
        return bounds.united(head.boundingRect().adjusted(-margin, -margin, margin, margin))

    def shape(self):
        stroker = QPainterPathStroker(self.pen())
        return super().shape().united(stroker.createStroke(self._arrowhead()))

    def paint(self, painter, option, widget=None):
        painter.strokePath(self._arrowhead(), self.pen())
        super().paint(painter, option, widget)


# ---------------------------------------------------------------------------
# Text item
# ---------------------------------------------------------------------------

class TextAnnotationItem(QGraphicsTextItem, AnnotationBase):
    """Free-floating text label with configurable font size."""

    def __init__(self, pos: QPointF, text: str, color: QColor, font_size: int,
                 page_num: int, raster_scale: float = 1.0):
        super().__init__(text)
        self.page_num = page_num
        self.ann_type = "text"
        self.text = text
        self._color = QColor(color)
        self._font_size = font_size
        self._raster_scale = raster_scale
        self._apply_style()
        self.setPos(pos)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.setAcceptHoverEvents(True)

    def _apply_style(self):
        self.setDefaultTextColor(self._color)
        self.document().setDocumentMargin(2 * self._raster_scale)
        self.setFont(_annotation_font(self._font_size, self._raster_scale))

    def set_raster_scale(self, scale: float):
        if scale != self._raster_scale:
            self.prepareGeometryChange()
            self._raster_scale = scale
            self._apply_style()

    def set_color(self, c: QColor):
        self._color = QColor(c)
        self._apply_style()
        self.update()

    # For a free-floating text label the text color *is* its color.
    def set_font_color(self, c: QColor):
        self.set_color(c)

    def set_font_size(self, size: int):
        # A label is exactly as big as its text, so the font size IS its
        # geometry. Without prepareGeometryChange the scene keeps the old
        # bounding rect indexed and the grown label paints outside its own
        # entry, leaving a trail behind a corner drag.
        self.prepareGeometryChange()
        self._font_size = size
        self._apply_style()
        self.update()

    # The corners that get a handle, and the only ones the canvas will resize
    # from. Named here so the paint below and PDFCanvas._get_text_handles can
    # never drift apart, which is how the handles came to be decorative.
    HANDLE_CORNERS = ("tl", "tr", "bl", "br")

    def text_rect(self) -> QRectF:
        """The label's own rect, without boundingRect's handle padding."""
        return QGraphicsTextItem.boundingRect(self)

    def scene_text_rect(self) -> QRectF:
        r = self.text_rect()
        return QRectF(self.mapToScene(r.topLeft()),
                      self.mapToScene(r.bottomRight())).normalized()

    def boundingRect(self) -> QRectF:
        extra = HANDLE_SIZE * 3
        return QGraphicsTextItem.boundingRect(self).adjusted(-extra, -extra, extra, extra)

    def paint(self, painter: QPainter, option, widget=None):
        saved = option.state
        option.state = option.state & ~QStyle.StateFlag.State_Selected
        super().paint(painter, option, widget)
        option.state = saved
        if self.isSelected():
            br = self.text_rect()
            m11 = painter.worldTransform().m11()
            hs = HANDLE_SIZE / m11 if m11 > 0 else HANDLE_SIZE
            pen_w = 1.0 / m11 if m11 > 0 else 1.0
            painter.save()
            painter.setPen(QPen(self.handle_color, pen_w, Qt.PenStyle.DashLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(br.adjusted(pen_w, pen_w, -pen_w, -pen_w))
            painter.setPen(QPen(self.handle_color, pen_w))
            painter.setBrush(QBrush(self.handle_fill))
            for x, y in [
                (br.left(), br.top()), (br.right(), br.top()),
                (br.left(), br.bottom()), (br.right(), br.bottom()),
            ]:
                painter.drawRect(QRectF(x - hs / 2, y - hs / 2, hs, hs))
            painter.restore()

    def to_annotation_dict(self, zoom: float) -> dict:
        pos = self.pos()
        br = self.text_rect()
        fitz_rect = fitz.Rect(
            pos.x() / zoom, pos.y() / zoom,
            (pos.x() + br.width()) / zoom, (pos.y() + br.height()) / zoom,
        )
        return {
            "type": "text",
            "fitz_rect": fitz_rect,
            "text": self.toPlainText(),
            "color": (self._color.redF(), self._color.greenF(), self._color.blueF()),
            "font_size": self._font_size,
        }

    def clone(self) -> "TextAnnotationItem":
        return TextAnnotationItem(
            self.pos(), self.toPlainText(), self._color, self._font_size,
            self.page_num, self._raster_scale,
        )


# ---------------------------------------------------------------------------
# Undo/redo: snapshots + commands
# ---------------------------------------------------------------------------

def style_snapshot(item) -> dict:
    """Capture every style/text attribute an annotation item might carry."""
    snap = {}
    for attr in ("_color", "_stroke", "_fill", "_opacity", "_line_width", "_font_size", "_font_color"):
        if hasattr(item, attr):
            v = getattr(item, attr)
            snap[attr] = QColor(v) if isinstance(v, QColor) else v
    snap["text"] = getattr(item, "text", "")
    if isinstance(item, TextAnnotationItem):
        snap["_plain"] = item.toPlainText()
    return snap


def style_restore(item, snap: dict):
    for attr, v in snap.items():
        if attr in ("text", "_plain"):
            continue
        setattr(item, attr, QColor(v) if isinstance(v, QColor) else v)
    item.text = snap.get("text", "")
    if isinstance(item, TextAnnotationItem):
        item.setPlainText(snap.get("_plain", ""))
        item.text = snap.get("_plain", "")
    if hasattr(item, "_apply_style"):
        item._apply_style()
    item.update()


def geometry_snapshot(item) -> dict:
    if isinstance(item, TextHighlightItem):
        return {"quads": item.quads, "pos": QPointF(item.pos())}
    if isinstance(item, LineAnnotationItem):
        return {"line": QLineF(item.line()), "pos": QPointF(item.pos())}
    if isinstance(item, TextAnnotationItem):
        # A label has no rect to snapshot: it is sized by its font, so the font
        # size is its geometry. Capturing pos too matters because scaling from
        # any corner but the top-left moves the item to keep the far corner
        # nailed where it was.
        return {"font_size": item._font_size, "pos": QPointF(item.pos())}
    return {"rect": QRectF(item.rect()), "pos": QPointF(item.pos())}


def geometry_restore(item, snap: dict):
    if "quads" in snap:
        item.set_quads(snap["quads"])
    elif "line" in snap:
        item.setLine(snap["line"])
    elif "font_size" in snap:
        item.set_font_size(snap["font_size"])
    else:
        item.setRect(snap["rect"])
    item.setPos(snap["pos"])
    item.update()


class _Command(QUndoCommand):
    """Base for canvas edits. The edit is already applied live when the command is
    constructed, so the first redo() (fired by QUndoStack.push) is a no-op."""

    def __init__(self, canvas, text: str):
        super().__init__(text)
        self._canvas = canvas
        self._skip_redo = True

    def affected_views(self) -> tuple:
        """The document this edit belongs to, for the window's stack.

        One stack now carries every tab in the window (see ui/undo.py), so a
        command has to say whose revision counter it moves. A bare canvas with
        no view behind it (tests, the smoke script) reports nothing and the
        bookkeeping simply does not run.
        """
        owner = self._canvas.revision_owner()
        return (owner,) if owner is not None else ()

    def redo(self):
        # BEFORE the skip. The edit is already applied live when the command is
        # constructed, so the push's own first redo() is a no-op for the scene
        # but it is still the first revision of this document.
        self._canvas.note_revision(1)
        if self._skip_redo:
            self._skip_redo = False
            return
        self._do_redo()
        self._canvas.annotation_changed.emit()

    def undo(self):
        self._canvas.note_revision(-1)
        self._do_undo()
        self._canvas.annotation_changed.emit()

    def _do_redo(self): ...
    def _do_undo(self): ...


class AddItemsCommand(_Command):
    def __init__(self, canvas, items, text="Add"):
        super().__init__(canvas, text)
        self._items = list(items)

    def _do_redo(self):
        self._canvas._scene.clearSelection()
        for it in self._items:
            self._canvas._attach_item(it)
            it.setSelected(True)

    def _do_undo(self):
        for it in self._items:
            self._canvas._detach_item(it)


class RemoveItemsCommand(_Command):
    def __init__(self, canvas, items, text="Delete"):
        super().__init__(canvas, text)
        self._items = list(items)

    def _do_redo(self):
        for it in self._items:
            self._canvas._detach_item(it)

    def _do_undo(self):
        self._canvas._scene.clearSelection()
        for it in self._items:
            self._canvas._attach_item(it)
            it.setSelected(True)


class LiftImageCommand(_Command):
    """Lifting an embedded image out of the page, as one undoable step.

    A lift is two edits at once: the image's placement operator leaves the page
    content, and an ImageAnnotationItem takes its place on the canvas. Undo puts
    both back, so the page renders exactly as it did before the image was
    touched. Only pushed when the placement-removal path ran. The redaction
    fallback rewrites the image's pixels, which restoring a content stream can't
    bring back, so there is nothing safe to undo there.
    """

    def __init__(self, canvas, item, page_num, before, after, text="Lift image"):
        super().__init__(canvas, text)
        self._item = item
        self._page_num = page_num
        self._before = before
        self._after = after

    def _apply(self, snapshot):
        self._canvas._doc.restore_page_content(self._page_num, snapshot)
        self._canvas._invalidate_embedded_scan()
        self._canvas._refresh_page_background(self._page_num)

    def _do_redo(self):
        self._canvas._attach_item(self._item)
        self._apply(self._after)

    def _do_undo(self):
        self._canvas._detach_item(self._item)
        self._apply(self._before)


class MoveCommand(_Command):
    def __init__(self, canvas, items, dx, dy, text="Move"):
        super().__init__(canvas, text)
        self._items = list(items)
        self._dx, self._dy = dx, dy

    def _do_redo(self):
        for it in self._items:
            it.moveBy(self._dx, self._dy)

    def _do_undo(self):
        for it in self._items:
            it.moveBy(-self._dx, -self._dy)


class NudgeCommand(MoveCommand):
    """Like MoveCommand but consecutive nudges of the same item set collapse into one."""

    def __init__(self, canvas, items, dx, dy):
        super().__init__(canvas, items, dx, dy, text="Nudge")
        owner = canvas.revision_owner()
        self._starts_from_saved_state = owner is not None and not owner.is_dirty()

    def id(self) -> int:
        return 0x4E5544  # "NUD"

    def mergeWith(self, other) -> bool:
        if (other._starts_from_saved_state
                or set(self._items) != set(other._items)):
            return False
        self._dx += other._dx
        self._dy += other._dy
        # Qt applied the new command before merging it into this one. Only
        # one command remains, so only one revision can be undone or redone.
        self._canvas.note_revision(-1)
        return True


class ResizeCommand(_Command):
    def __init__(self, canvas, item, before, after, text="Resize"):
        super().__init__(canvas, text)
        self._item = item
        self._before, self._after = before, after

    def _do_redo(self):
        geometry_restore(self._item, self._after)

    def _do_undo(self):
        geometry_restore(self._item, self._before)


class StyleCommand(_Command):
    def __init__(self, canvas, before, after, text="Change style"):
        super().__init__(canvas, text)
        self._before = before  # list of (item, snapshot)
        self._after = after

    def _do_redo(self):
        for it, snap in self._after:
            style_restore(it, snap)
        self._canvas._on_selection_changed()

    def _do_undo(self):
        for it, snap in self._before:
            style_restore(it, snap)
        self._canvas._on_selection_changed()


class LayerOrderCommand(_Command):
    def __init__(self, canvas, before, after, text):
        super().__init__(canvas, text)
        self._before = before
        self._after = after

    def _do_redo(self):
        for item, z in self._after:
            item.setZValue(z)

    def _do_undo(self):
        for item, z in self._before:
            item.setZValue(z)


# ---------------------------------------------------------------------------
# Canvas
# ---------------------------------------------------------------------------

class PDFCanvas(QGraphicsView):
    annotation_changed = Signal()
    selection_changed = Signal(dict)
    page_changed = Signal(int)   # canvas-initiated page turn (continuous scroll)
    zoom_changed = Signal()
    link_activated = Signal(int, object, float)
    fit_mode_broken = Signal()   # emitted when the user zooms manually while fit is active
    page_loaded = Signal(int)    # a page render just completed (search bar re-applies hits)
    text_selection_changed = Signal(int)   # characters of page text now selected (0 = none)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self._scene.selectionChanged.connect(self._on_selection_changed)

        self._doc = None
        self._current_page = 0
        # The RASTER scale: how many pixels a page is drawn at per PDF point.
        # Not the view zoom (see view_scale). Replaced in set_document by
        # whatever the document decided for itself; the ladder's floor is the
        # value to sit at while there is no document, because it is what every
        # build before adaptive scaling used for everything.
        self._zoom = RENDER_SCALE_LADDER[0]
        self._bg_item: PageBackgroundItem | None = None

        self._page_annotations: dict[int, list] = {}

        # Embedded images on the CURRENT page, as (xref, fitz.Rect in PDF coords).
        # Scanned lazily on first use (deferred off the page-load path); clicking
        # one "lifts" it into a movable object.
        self._embedded_images = None          # None = not yet scanned for this page
        self._embedded_images_page = -1       # page the current scan belongs to

        # Tool state: stroke (outline/line) and fill are now independent colors.
        self._tool = "select"
        self._stroke_color = QColor(255, 255, 0)
        self._fill_color = QColor(255, 255, 0)
        self._opacity = 0.5
        self._fill_enabled = False
        self._line_width = 2.0
        self._line_color = QColor(self._stroke_color)
        self._line_opacity = self._opacity
        self._standalone_line_width = 2.0
        self._font_size = 12
        self._font_color = QColor(0, 0, 0)
        self._rect_font_size = self._font_size
        self._rect_font_color = QColor(self._font_color)
        self._opacity_preview_items = ()

        # Drawing state
        self._drawing = False
        self._draw_start: QPointF | None = None
        self._temp_item = None

        # Move/drag state (a drag moves every item in _drag_items together)
        self._drag_items: list = []
        self._drag_start: QPointF | None = None
        self._drag_total = QPointF(0, 0)
        self._drag_moved = False
        self._duplicating = False
        self._dup_clones: list = []
        # Net displacement is computed from a fixed anchor so Shift can axis-lock it.
        self._drag_anchor: QPointF | None = None
        self._drag_applied = QPointF(0, 0)

        # Panning. Space held is a temporary override that remembers the tool it
        # interrupted; a middle-button drag pans from any tool at all.
        self._space_pan_prev: str | None = None
        self._mid_pan_last = None

        # Marquee (rubber-band) selection state
        self._press_empty_pos: QPointF | None = None
        self._page_links = None
        self._pressed_link = None
        self._scroll_placement_token = 0
        self._press_additive = False
        self._rubber_item: QGraphicsRectItem | None = None
        # An embedded image under the press becomes liftable only if the gesture
        # turns into a drag. A plain click / double-click never lifts.
        self._lift_candidate = None

        # Resize state
        self._resize_item: AnnotationBase | None = None
        self._resize_handle: str | None = None
        self._resize_orig_pos: QPointF | None = None
        self._resize_orig_rect: QRectF | None = None
        self._resize_orig_font: int | None = None
        self._resize_before: dict | None = None

        # Undo/redo. This one is the FALLBACK, for a canvas standing on its own
        # (tests, the smoke script). Inside the app a DocumentView hands over
        # the window's shared stack: see set_undo_stack and ui/undo.py.
        self._undo_stack = QUndoStack(self)
        self._owns_undo_stack = True
        # The DocumentView whose dirty state this canvas's edits move, or None.
        self._revision_owner = None

        # In-app annotation clipboard (clones of copied items)
        self._clipboard_items: list = []

        # Transient text-search highlight overlays (current page only)
        self._search_items: list = []

        # Page-text selection. The page's own words (not annotation text), cached
        # per (page, raster scale) because hit-testing runs on every mouse move
        # and re-extracting a P&ID's text each time would be felt.
        self._words: list[PageWord] = []
        self._words_key = None            # (page_num, zoom) the cache belongs to
        self._word_band = 0.0             # band height for the y-bucket index
        self._word_bands: dict[int, list[int]] = {}
        self._text_range: tuple[int, int] | None = None   # inclusive word indices
        self._text_anchor: int | None = None              # where the drag started
        self._text_selecting = False
        self._text_sel_items: list = []
        self._text_sel_fill = QColor(LIGHT.accent)
        self._text_sel_fill.setAlpha(_TEXT_SELECTION_ALPHA)
        # Triple-click bookkeeping: when the last double-click landed, and where.
        self._last_dbl = QElapsedTimer()
        self._last_dbl_vp = None

        # Copy-confirmation flash: a brief pulsing outline over the copied items
        self._flash_items: list = []
        self._flash_step = 0
        self._flash_total = 8
        self._flash_timer = QTimer(self)
        self._flash_timer.setInterval(40)
        self._flash_timer.timeout.connect(self._on_flash_tick)

        # Where to position the next rendered page: a continuous-scroll page turn
        # lands at the top (scrolled down) or bottom (scrolled up) of the new page.
        self._pending_scroll_to: str | None = None

        # Page-render debounce so blitzing through pages only renders the landing.
        self._pending_page: int | None = None
        self._page_timer = QTimer(self)
        self._page_timer.setSingleShot(True)
        self._page_timer.timeout.connect(self._render_pending_page)

        # Interaction "settle": smooth pixmap scaling is turned off while actively
        # drawing/dragging/zooming (cheap nearest-neighbour repaints on a big page)
        # and restored once motion stops, so markup never lags.
        self._smooth_on = True
        self._settle_timer = QTimer(self)
        self._settle_timer.setSingleShot(True)
        self._settle_timer.timeout.connect(self._end_active_render)

        # View mode: one of FIT_MODES' keys, kept applied across page loads and
        # resizes. None means a manual zoom that nothing re-fits.
        self._fit_mode: str | None = None

        # Wheel travel spent pushing against a scroll edge, and the direction it
        # went in. A notch's worth turns the page; see _wheel_turns_page.
        self._wheel_turn_accum = 0.0
        self._wheel_turn_dir = 0

        # Fires while a drag is active and the cursor is near a viewport edge
        self._autoscroll_timer = QTimer(self)
        self._autoscroll_timer.setInterval(16)
        self._autoscroll_timer.timeout.connect(self._do_autoscroll)
        self._autoscroll_dx = 0
        self._autoscroll_dy = 0

        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        # Our custom paint() methods manage their own painter state, so Qt needn't
        # save/restore it between items.
        self.setOptimizationFlag(
            QGraphicsView.OptimizationFlag.DontSavePainterState, True)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        # NoAnchor: wheelEvent re-anchors the zoom under the cursor manually so that
        # Ctrl+scroll keeps the point under the mouse fixed instead of drifting.
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.NoAnchor)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self._backdrop_color = QColor(LIGHT.canvas)  # themed via apply_palette()
        self.setBackgroundBrush(QBrush(self._backdrop_color))
        # Selection chrome the stylesheet cannot reach: the rubber band, the
        # locate flash and the search hits. Themed via apply_palette().
        self._accent = QColor(LIGHT.accent)
        self._hit_current_fill = QColor(LIGHT.accent)
        self._hit_current_fill.setAlpha(_HIT_CURRENT_ALPHA)
        self._hit_fill = QColor(LIGHT.accent)
        self._hit_fill.setAlpha(_HIT_ALPHA)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._page_detail = ViewportDetail(self)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def undo_stack(self) -> QUndoStack:
        return self._undo_stack

    def set_undo_stack(self, stack):
        """Push this canvas's edits onto somebody else's history.

        The window's, in practice: a cross-document page move is one command
        that touches two documents, and it can only be one command if there is
        one stack. See ui/undo.py for why that is not negotiable.

        Passing None hands the canvas a private stack back, which is what keeps
        a bare canvas (tests, the smoke script) working unchanged.
        """
        if stack is None:
            self._undo_stack = QUndoStack(self)
            self._owns_undo_stack = True
        else:
            self._undo_stack = stack
            self._owns_undo_stack = False

    def set_revision_owner(self, owner):
        """Name the DocumentView whose dirty state this canvas's edits move."""
        self._revision_owner = owner

    def revision_owner(self):
        """The DocumentView this canvas's edits dirty, or None."""
        return self._revision_owner

    def clear_own_history(self):
        """Put this document's undo history out of reach, and nobody else's.

        A canvas that owns its stack just clears it. A canvas SHARING the
        window's stack cannot: the other tabs' history is in there too. What it
        can do is drop the whole history when this document is actually named
        in it, which is what `WindowUndoStack.drop_history_for` decides. A tab
        nothing has edited costs nothing, and that is the common case.
        """
        if self._owns_undo_stack:
            self._undo_stack.clear()
            return
        dropper = getattr(self._undo_stack, "drop_history_for", None)
        if dropper is not None:
            dropper(self._revision_owner)

    def note_revision(self, delta: int):
        """Tell the owning document one of its edits was applied or taken back.

        Dirty state is a per-document revision counter now, because one shared
        stack's isClean() cannot answer the question for three documents at
        once. Silent when nobody owns this canvas.
        """
        owner = self._revision_owner
        if owner is not None:
            owner.note_revision(delta)

    def set_backdrop_color(self, color):
        """Set the color of the work area behind the page (themed light/dark)."""
        self._backdrop_color = QColor(color)
        self.setBackgroundBrush(QBrush(self._backdrop_color))

    def apply_palette(self, palette):
        """Re-tint everything this view draws in code: the work-area backdrop,
        the selection handles on every annotation item, the marquee, the locate
        flash and the search hits. Called once at start and on every light/dark
        toggle, the same way the page panel, organizer and toolbar are.

        QSS cannot reach any of this because it is drawn inside paint() and
        drawForeground(), which is how the canvas ended up on Windows blue while
        the rest of the app was on the accent."""
        self.set_backdrop_color(palette.canvas)
        AnnotationBase.handle_color = QColor(palette.accent)
        self._accent = QColor(palette.accent)
        self._hit_current_fill = QColor(palette.accent)
        self._hit_current_fill.setAlpha(_HIT_CURRENT_ALPHA)
        self._hit_fill = QColor(palette.accent)
        self._hit_fill.setAlpha(_HIT_ALPHA)
        self._text_sel_fill = QColor(palette.accent)
        self._text_sel_fill.setAlpha(_TEXT_SELECTION_ALPHA)
        self._paint_text_selection()   # re-tint a selection that is already up
        self.viewport().update()

    def _push(self, command):
        self._undo_stack.push(command)

    def _attach_item(self, item):
        """Add an item to the scene and its page's annotation list (idempotent)."""
        if isinstance(item, (RectAnnotationItem, LineAnnotationItem)):
            if item._raster_scale != self._zoom:
                item._raster_scale = self._zoom
                item._apply_style()
        elif isinstance(item, AnnotationItem):
            item._raster_scale = self._zoom
        elif isinstance(item, TextAnnotationItem):
            item.set_raster_scale(self._zoom)
        if item.scene() is None:
            self._scene.addItem(item)
        lst = self._page_annotations.setdefault(item.page_num, [])
        if item not in lst:
            lst.append(item)
        item.setVisible(item.page_num == self._current_page)

    def _detach_item(self, item):
        """Remove an item from the scene and its page's annotation list."""
        if item.scene() is not None:
            self._scene.removeItem(item)
        lst = self._page_annotations.get(item.page_num, [])
        if item in lst:
            lst.remove(item)

    def _invalidate_embedded_scan(self):
        """Force the next embedded-image hit-test to re-scan the current page.

        Used whenever a page's content changes underneath the scan (a lift, or a
        lift being undone), because the scan is keyed on a page whose images may
        no longer be the ones it recorded.
        """
        self._embedded_images = None
        self._embedded_images_page = -1

    def _refresh_page_background(self, page_num: int):
        """Re-render the page behind the markup after its content changed."""
        if self._bg_item is not None and self._doc and page_num == self._current_page:
            self._draw_page_background(page_num)
            # The page's text may have moved with its content (a lift, an OCR
            # pass). The word cache is keyed on page+scale, neither of which
            # changed, so it has to be dropped by hand.
            self.clear_text_selection()
            self._forget_page_words()

    def _cancel_interaction(self):
        """Drop any in-progress marquee/drag so a page or tool switch starts clean.

        The page-text selection goes with it, which is what makes the selection
        clear on a page change and on a tool change: both go through here.
        """
        self._clear_opacity_preview()
        self._page_links = None
        self._pressed_link = None
        self._scroll_placement_token += 1
        self.clear_text_selection()
        if self._rubber_item is not None and self._rubber_item.scene() is not None:
            self._scene.removeItem(self._rubber_item)
        self._rubber_item = None
        self._press_empty_pos = None
        self._lift_candidate = None
        self._drag_items = []
        self._drag_start = None
        self._drag_moved = False
        self._duplicating = False
        self._dup_clones = []
        self._drag_anchor = None
        self._drag_applied = QPointF(0, 0)

    def release_page_detail(self):
        self._page_detail.reset()

    def set_document(self, doc):
        self.release_page_detail()
        self._doc = doc
        # Fix the scene units before drawing anything. Background pixmaps can
        # have different resolutions without changing the existing markup.
        self._zoom = doc.render_scale() if doc else RENDER_SCALE_LADDER[0]
        self._page_annotations.clear()
        self._embedded_images = None
        self._embedded_images_page = -1
        self._pending_page = None
        self._current_page = 0
        self._scene.clear()          # deletes any search/selection overlays C++-side too
        self._search_items = []
        self._text_sel_items = []
        self._forget_page_words()
        self._bg_item = None
        self.clear_own_history()
        self._cancel_interaction()
        if doc and doc.page_count() > 0:
            self._load_page(0)

    def set_page(self, page_num: int, immediate: bool = False):
        """Switch to a page. Navigation debounces the heavy render so fast paging
        stays smooth; structural callers (delete/reorder) pass immediate=True so the
        new page is rendered synchronously before they read it back."""
        if not self._doc:
            return
        if not (0 <= page_num < self._doc.page_count()):
            return
        if page_num == self._current_page and not immediate:
            return
        self._page_detail.reset()
        self._cancel_interaction()
        # Hide the outgoing page's overlays now; the incoming page's background and
        # overlays are drawn by the (possibly debounced) render.
        for item in self._page_annotations.get(self._current_page, []):
            item.setVisible(False)
        self._current_page = page_num
        self._pending_page = page_num
        if immediate:
            self._render_pending_page()
        else:
            self._page_timer.start(PAGE_RENDER_DEBOUNCE_MS)

    # ------------------------------------------------------------------
    # Text-search highlights (transient, never part of the annotation model)
    # ------------------------------------------------------------------

    def set_search_hits(self, rects, current_index: int = -1):
        """Overlay translucent boxes for text-search hits on the CURRENT page.

        `rects` are fitz.Rects in the page's UNROTATED user space, in points,
        which is what PDFDocument.search_text returns. Getting to scene coords
        is `_text_matrix()`, exactly as it is for `get_text("words")`, and NOT
        `rect * _zoom`: the pixmap under these boxes is rendered with the page's
        rotation applied, so on a rotated page multiplying by the raster scale
        alone lands the highlight somewhere other than the text it matched.
        The hit at `current_index` is emphasised and scrolled into view.
        These are plain QGraphicsRectItems, NOT AnnotationBase, so the canvas's
        picking/serialisation only ever looks at AnnotationBase, so search
        overlays can't be dragged, saved, or copied.
        """
        self.clear_search_hits()
        if not rects:
            return
        if not self._doc or not self._doc.doc or self._zoom <= 0:
            return
        try:
            m = self._text_matrix()
        except Exception as e:
            print(f"Search highlight transform error: {e}")
            return
        current_item = None
        for i, r in enumerate(rects):
            t = fitz.Rect(r) * m
            rect = QRectF(QPointF(t.x0, t.y0),
                          QPointF(t.x1, t.y1)).normalized().adjusted(-2, -2, 2, 2)
            item = self._scene.addRect(rect)
            if i == current_index:
                item.setBrush(self._hit_current_fill)
                item.setPen(QPen(self._accent, 1.5))
                current_item = item
            else:
                item.setBrush(self._hit_fill)
                item.setPen(QPen(Qt.PenStyle.NoPen))
            item.setZValue(40)
            item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            self._search_items.append(item)
        if current_item is not None:
            self.centerOn(current_item)

    def clear_search_hits(self):
        for item in self._search_items:
            try:
                if item.scene() is not None:
                    self._scene.removeItem(item)
            except RuntimeError:
                pass   # C++ side already deleted (e.g. scene.clear on close)
        self._search_items = []

    # ------------------------------------------------------------------
    # Page-text selection
    #
    # NOT A TOOL. Selecting text is what the SELECT pointer does when the press
    # lands on a word and not on an annotation, a resize handle or empty page.
    # A tool of its own was the other option and it is the wrong one here: the
    # thing this exists for is lifting a tag number out of a P&ID while you are
    # marking the same drawing up, and a mode you have to switch into and back
    # out of taxes exactly that. It is also what every PDF reader does, so the
    # gesture is already in the user's hands. The cost is that a marquee can no
    # longer be STARTED on top of a word; it can still be started anywhere else
    # on the page, which on a drawing is nearly all of it.
    #
    # Precedence on a select-tool press, and the order matters:
    #   resize handle > annotation > word > embedded image > empty (marquee).
    #
    # Selection is by whole words. A commissioning engineer wants "4100-PU-001",
    # not four characters of it, and word granularity means the copied string
    # comes straight out of PyMuPDF's own tokens instead of being re-extracted
    # from a bounding box that would sweep in whatever else shares the line.
    # ------------------------------------------------------------------

    def _text_matrix(self) -> "fitz.Matrix":
        """PDF user space -> scene (rendered pixel) coordinates for this page.

        Two steps, and the first one is the one that is easy to miss.
        `get_text("words")` and `search_for` both answer in the page's UNROTATED
        user space, while the pixmap the canvas draws is rendered with the
        rotation applied. `page.rotation_matrix` is the mapping between them for
        every page, rot=0 included (where it is the identity). Only then does
        the raster scale apply. Same transform `_embedded_image_at` uses, and
        for the same reason; it was verified there against ground truth.
        """
        page = self._doc.doc[self._current_page]
        return page.rotation_matrix * fitz.Matrix(self._zoom, self._zoom)

    def _build_page_words(self, page_num: int) -> list:
        if (not self._doc or not self._doc.doc or self._zoom <= 0
                or page_num >= self._doc.page_count()):
            return []
        try:
            page = self._doc.doc[page_num]
            m = page.rotation_matrix * fitz.Matrix(self._zoom, self._zoom)
            out = []
            for x0, y0, x1, y1, text, block, line, index in page.get_text("words"):
                r = fitz.Rect(x0, y0, x1, y1) * m
                rect = QRectF(QPointF(r.x0, r.y0), QPointF(r.x1, r.y1)).normalized()
                out.append(PageWord(rect, text, block, line, index))
        except Exception as e:
            # A page whose text cannot be read is a page with no selectable
            # text, which is a state this already handles. It is not a reason
            # to break a click.
            print(f"Text extraction error (page {page_num}): {e}")
            return []
        # Reading order. get_text already returns this order, but the range
        # arithmetic below depends on it, so it is asserted rather than assumed.
        out.sort(key=lambda w: (w.block, w.line, w.index))
        return out

    def _forget_page_words(self):
        """Drop the cached word list so the next hit-test re-extracts."""
        self._words = []
        self._words_key = None
        self._word_band = 0.0
        self._word_bands = {}

    def page_words(self) -> list:
        """Every word on the current page, in scene coordinates and reading order.

        Empty list on a page with no text layer, which is what a scan is, and
        which every caller here treats as "there is nothing to select" rather
        than as an error.
        """
        key = (self._current_page, self._zoom)
        if self._words_key != key:
            self._words = self._build_page_words(self._current_page)
            self._words_key = key
            self._word_band, self._word_bands = self._index_words(self._words)
        return self._words

    def page_has_selectable_text(self) -> bool:
        """True if the current page carries text a selection could pick up."""
        return bool(self.page_words())

    @staticmethod
    def _index_words(words: list) -> tuple[float, dict]:
        """Bucket word indices by horizontal band, for O(few) hover hit-tests."""
        if not words:
            return 0.0, {}
        band = max(_TEXT_BAND_MIN,
                   sum(w.rect.height() for w in words) / len(words))
        bands: dict[int, list[int]] = {}
        for i, w in enumerate(words):
            first = int(w.rect.top() // band)
            last = int(w.rect.bottom() // band)
            for b in range(first, last + 1):
                bands.setdefault(b, []).append(i)
        return band, bands

    def _word_index_at(self, scene_pos: QPointF, nearest: bool = False):
        """Index of the word under scene_pos, or None.

        `nearest` is for a drag in progress: once a selection has started, the
        cursor wandering into the gutter should extend along the line it is
        level with rather than dropping the selection. A PRESS never uses it,
        which is what leaves empty page free for the marquee.
        """
        words = self.page_words()
        if not words:
            return None
        if self._word_band > 0:
            lo = int((scene_pos.y() - TEXT_HIT_SLOP) // self._word_band)
            hi = int((scene_pos.y() + TEXT_HIT_SLOP) // self._word_band)
            for b in range(lo, hi + 1):
                for i in self._word_bands.get(b, ()):
                    if words[i].rect.adjusted(
                            -TEXT_HIT_SLOP, -TEXT_HIT_SLOP,
                            TEXT_HIT_SLOP, TEXT_HIT_SLOP).contains(scene_pos):
                        return i
        if not nearest:
            return None
        # Vertical distance dominates so that dragging off the right-hand end of
        # a line runs on along THAT line instead of jumping to whatever column
        # happens to be closest in a straight line.
        best, best_key = None, None
        for i, w in enumerate(words):
            r = w.rect
            dy = 0.0 if r.top() <= scene_pos.y() <= r.bottom() else \
                min(abs(scene_pos.y() - r.top()), abs(scene_pos.y() - r.bottom()))
            dx = 0.0 if r.left() <= scene_pos.x() <= r.right() else \
                min(abs(scene_pos.x() - r.left()), abs(scene_pos.x() - r.right()))
            key = (dy, dx)
            if best_key is None or key < best_key:
                best, best_key = i, key
        return best

    def _clear_text_overlays(self):
        # A copy-confirmation flash may still be pulsing over these. Take them
        # out of it first: drawForeground reads sceneBoundingRect off whatever
        # is in that list, and a page change is free to delete them C++-side.
        if self._flash_items:
            self._flash_items = [i for i in self._flash_items
                                 if i not in self._text_sel_items]
        for item in self._text_sel_items:
            try:
                if item.scene() is not None:
                    self._scene.removeItem(item)
            except RuntimeError:
                pass   # C++ side already deleted (e.g. scene.clear on close)
        self._text_sel_items = []

    def _paint_text_selection(self):
        """Redraw the wash over the selected words.

        Plain QGraphicsRectItems that take no mouse buttons, exactly like the
        search hits: the canvas only ever picks and serialises AnnotationBase,
        so a selection cannot be dragged, saved or copied as an object.
        """
        self._clear_text_overlays()
        if self._text_range is None:
            return
        lo, hi = self._text_range
        for w in self.page_words()[lo:hi + 1]:
            item = self._scene.addRect(w.rect.adjusted(-1, -1, 1, 1))
            item.setBrush(self._text_sel_fill)
            item.setPen(QPen(Qt.PenStyle.NoPen))
            item.setZValue(30)
            item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            self._text_sel_items.append(item)

    def _set_text_range(self, start, end):
        if start is None or end is None:
            self.clear_text_selection()
            return
        self._text_range = (start, end) if start <= end else (end, start)
        self._paint_text_selection()
        self.text_selection_changed.emit(len(self.selected_text()))

    def clear_text_selection(self):
        """Drop the page-text selection, if there is one."""
        had = self._text_range is not None
        self._text_range = None
        self._text_anchor = None
        self._text_selecting = False
        self._clear_text_overlays()
        if had:
            self.text_selection_changed.emit(0)

    def has_text_selection(self) -> bool:
        return self._text_range is not None

    def selected_text(self) -> str:
        """The selected words as plain text, one line per line of the page.

        Built from the words themselves rather than by re-extracting a clip
        rect, because a clip over a multi-line range is a BOX, and a box across
        a P&ID's title block picks up three neighbouring columns as well.
        """
        if self._text_range is None:
            return ""
        lo, hi = self._text_range
        lines, current, key = [], [], None
        for w in self.page_words()[lo:hi + 1]:
            k = (w.block, w.line)
            if key is not None and k != key:
                lines.append(" ".join(current))
                current = []
            key = k
            current.append(w.text)
        if current:
            lines.append(" ".join(current))
        return "\n".join(lines)

    def select_word_at(self, scene_pos: QPointF) -> bool:
        """Select the single word under scene_pos. False if there isn't one."""
        i = self._word_index_at(scene_pos)
        if i is None:
            self.clear_text_selection()
            return False
        self._text_anchor = i
        self._set_text_range(i, i)
        return True

    def select_line_at(self, scene_pos: QPointF) -> bool:
        """Select the whole line the word under scene_pos belongs to."""
        i = self._word_index_at(scene_pos)
        if i is None:
            self.clear_text_selection()
            return False
        words = self.page_words()
        key = (words[i].block, words[i].line)
        lo = hi = i
        while lo > 0 and (words[lo - 1].block, words[lo - 1].line) == key:
            lo -= 1
        while hi + 1 < len(words) and (words[hi + 1].block, words[hi + 1].line) == key:
            hi += 1
        self._text_anchor = lo
        self._set_text_range(lo, hi)
        return True

    def select_all_text(self) -> bool:
        """Select every word on the current page. False on a page with none."""
        words = self.page_words()
        if not words:
            self.clear_text_selection()
            return False
        self._text_anchor = 0
        self._set_text_range(0, len(words) - 1)
        return True

    @staticmethod
    def _word_line_quad(rect, direction):
        """Keep quad vertex roles aligned with a right-angle text baseline."""
        q = rect.quad
        dx, dy = direction
        if dy > 0.999:
            return fitz.Quad(q.ur, q.lr, q.ul, q.ll)
        if dy < -0.999:
            return fitz.Quad(q.ll, q.ul, q.lr, q.ur)
        if dx < -0.999:
            return fitz.Quad(q.lr, q.ll, q.ur, q.ul)
        return q

    def highlight_text_selection(self) -> bool:
        """Turn the selected words into one editable text markup annotation."""
        if not self.has_text_selection() or self._doc is None or not self._doc.doc:
            return False
        visible = self._text_matrix()
        unrotated = ~visible
        lines = {}
        start, end = self._text_range
        for word in self.page_words()[start:end + 1]:
            box = word.rect
            rect = fitz.Rect(box.left(), box.top(), box.right(), box.bottom()) * unrotated
            key = (word.block, word.line)
            if key in lines:
                lines[key] |= rect
            else:
                lines[key] = rect
        # The word API gives boxes but no baseline direction. Read line
        # directions only when making a highlight, without extracting images.
        page = self._doc.doc[self._current_page]
        try:
            blocks = page.get_text("dict", flags=fitz.TEXTFLAGS_WORDS)["blocks"]
            directions = {(block["number"], line_index): line["dir"]
                          for block in blocks if block["type"] == 0
                          for line_index, line in enumerate(block["lines"])}
        except RuntimeError:
            directions = {}
        quads = [self._word_line_quad(rect, directions.get(key, (1, 0))) * visible
                 for key, rect in lines.items() if not rect.is_empty]
        quads = [tuple(QPointF(p.x, p.y) for p in quad) for quad in quads]
        if not quads:
            return False
        self.clear_text_selection()
        self._scene.clearSelection()
        item = TextHighlightItem(quads, QColor("#ffff00"), 0.45, self._current_page)
        self._attach_item(item)
        item.setSelected(True)
        self._push(AddItemsCommand(self, [item], "Highlight text"))
        self.annotation_changed.emit()
        return True

    def contextMenuEvent(self, event):
        if not self.has_text_selection():
            super().contextMenuEvent(event)
            return
        menu = QMenu(self)
        menu.addAction("Highlight Selected Text", self.highlight_text_selection)
        menu.addAction("Copy", self.copy_text_selection)
        menu.exec(event.globalPos())
        event.accept()

    def copy_text_selection(self) -> str:
        """Put the selected page text on the SYSTEM clipboard and flash it.

        Returns the copied string, empty if there was nothing selected. The
        flash is the app's existing copy confirmation (see _flash): an outline
        that pulses and fades, no popup to dismiss.
        """
        text = self.selected_text()
        if not text:
            return ""
        QApplication.clipboard().setText(text)
        self._flash(list(self._text_sel_items))
        return text

    def _begin_text_selection(self, scene_pos: QPointF, extend: bool) -> bool:
        """Start, or Shift-extend, a text selection at scene_pos.

        False when the press is not on a word, and that return is load-bearing:
        it is what lets the press fall through to the embedded-image lift and
        the marquee, so a page with no text layer behaves exactly as it did
        before any of this existed.
        """
        if extend and self._text_range is not None and self._text_anchor is not None:
            i = self._word_index_at(scene_pos, nearest=True)
            if i is None:
                return False
        else:
            i = self._word_index_at(scene_pos)
            if i is None:
                return False
            self._text_anchor = i
        self._text_selecting = True
        self._drag_items = []
        self._drag_start = None
        self._press_empty_pos = None
        self._lift_candidate = None
        self._set_text_range(self._text_anchor, i)
        return True

    def _text_double_click(self, event, scene_pos: QPointF):
        """Double-click on the page: select the word, or explain why there isn't one."""
        if not self.page_words():
            self.clear_text_selection()
            if self._doc and self._doc.doc:
                QToolTip.showText(QCursor.pos(), NO_TEXT_LAYER_HINT, self)
            return
        self._last_dbl.restart()
        self._last_dbl_vp = event.pos()
        self.select_word_at(scene_pos)

    def _is_triple_click(self, event) -> bool:
        """True if this press is the third click of a triple on the same spot."""
        if not self._last_dbl.isValid() or self._last_dbl_vp is None:
            return False
        if self._last_dbl.elapsed() > QApplication.doubleClickInterval():
            return False
        delta = event.pos() - self._last_dbl_vp
        return (abs(delta.x()) + abs(delta.y())) <= TRIPLE_CLICK_SLOP_PX

    def choose_markup_tool(self, tool):
        self.set_tool(tool)
        if tool != "select":
            self._scene.clearSelection()
        self._on_selection_changed()

    def set_tool(self, tool: str):
        self._cancel_interaction()
        self._tool = tool
        # Pan hands the drag to QGraphicsView's own ScrollHandDrag, which scrolls
        # the view and sets the open/closed hand cursor itself. Every other tool
        # goes back to NoDrag, because the marquee is drawn by hand here (see
        # _rubber_item) and Qt's RubberBandDrag would fight it.
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag if tool == "pan"
                         else QGraphicsView.DragMode.NoDrag)
        # ScrollHandDrag on its own still hands the press down to items, so a pan
        # drag would select whatever it started on. Non-interactive stops events
        # reaching items while leaving the drag mode's own scrolling intact,
        # which is what makes pan genuinely read-only.
        self.setInteractive(tool != "pan")
        _cursors = {
            "select": Qt.CursorShape.ArrowCursor,
            "text":   Qt.CursorShape.IBeamCursor,
            "pan":    Qt.CursorShape.OpenHandCursor,
        }
        self.setCursor(_cursors.get(tool, Qt.CursorShape.CrossCursor))

    def is_panning(self) -> bool:
        """True while a drag would move the view rather than anything on the page."""
        return self._tool == "pan" or self._mid_pan_last is not None

    def _restore_tool_cursor(self):
        """Put the cursor back to whatever the active tool asks for."""
        self.setCursor({
            "select": Qt.CursorShape.ArrowCursor,
            "text":   Qt.CursorShape.IBeamCursor,
            "pan":    Qt.CursorShape.OpenHandCursor,
        }.get(self._tool, Qt.CursorShape.CrossCursor))

    def _pan_view_by(self, dx: int, dy: int):
        """Scroll the view so the page moves with the cursor by (dx, dy) pixels."""
        h, v = self.horizontalScrollBar(), self.verticalScrollBar()
        h.setValue(h.value() - dx)
        v.setValue(v.value() - dy)
        self._mark_interacting()   # fast scaling while the page is moving

    def begin_space_pan(self) -> bool:
        """Hold-to-pan: switch to the pan tool and remember what to go back to.

        Space-as-a-temporary-hand is the convention in every drawing app, and it
        is a hold, not a toggle, so the toolbar button is deliberately left alone
        (the tool the user chose is still the tool they get back on release).
        """
        if self._space_pan_prev is not None or self._tool == "pan":
            return False
        self._space_pan_prev = self._tool
        self.set_tool("pan")
        return True

    def end_space_pan(self) -> bool:
        """Release the space override and go back to the interrupted tool."""
        if self._space_pan_prev is None:
            return False
        self.set_tool(self._space_pan_prev)
        self._space_pan_prev = None
        return True

    # ------------------------------------------------------------------
    # Fit-to-view
    # ------------------------------------------------------------------

    def fit_page(self):
        """Zoom so the current page fills the viewport with modest padding."""
        sr = self._scene.sceneRect()
        if sr.width() <= 0 or sr.height() <= 0:
            return
        vp = self.viewport()
        vw, vh = vp.width(), vp.height()
        if vw <= 0 or vh <= 0:
            return
        # 5% padding on each side (90% of viewport used for the page)
        scale = min(vw / sr.width(), vh / sr.height()) * 0.90
        self.resetTransform()
        self.scale(scale, scale)
        self.centerOn(sr.center())

    def fit_width(self):
        """Zoom so the page's full width fits the viewport, keeping the scroll
        position down the page where it was."""
        sr = self._scene.sceneRect()
        vp = self.viewport()
        if sr.width() <= 0 or vp.width() <= 0:
            return
        keep_y = self.mapToScene(vp.rect().center()).y()
        scale = (vp.width() / sr.width()) * _FIT_AXIS_PADDING
        self.resetTransform()
        self.scale(scale, scale)
        self.centerOn(sr.center().x(), keep_y)

    def fit_height(self):
        """Zoom so the page's full height fits the viewport, keeping the scroll
        position across the page where it was."""
        sr = self._scene.sceneRect()
        vp = self.viewport()
        if sr.height() <= 0 or vp.height() <= 0:
            return
        keep_x = self.mapToScene(vp.rect().center()).x()
        scale = (vp.height() / sr.height()) * _FIT_AXIS_PADDING
        self.resetTransform()
        self.scale(scale, scale)
        self.centerOn(keep_x, sr.center().y())

    def actual_size(self):
        """Show the page at 100%: one PDF point to one screen pixel.

        The scene uses self._zoom units per PDF point. The view transform
        divides by that scale, independently of the background resolution.
        """
        if self._zoom <= 0:
            return
        centre = self.mapToScene(self.viewport().rect().center())
        self.resetTransform()
        self.scale(1.0 / self._zoom, 1.0 / self._zoom)
        self.centerOn(centre)

    def set_fit_mode(self, mode):
        """Set the view mode and apply it now.

        `mode` is one of FIT_MODES, or None for "no mode" (a manual zoom). The
        names match core.settings' view.default_fit_mode values so the two agree.
        """
        self._fit_mode = mode if mode in FIT_MODES else None
        self._apply_fit_if_active()

    def fit_mode(self):
        return self._fit_mode

    def view_scale(self) -> float:
        """How far the view is zoomed, as the scale on its transform.

        This is the number fit modes and Ctrl+wheel change. The saved session
        also records the document's scene scale so the product still gives the
        same zoom in screen pixels per PDF point when the file reopens.
        """
        return self.transform().m11()

    def raster_scale(self) -> float:
        """Scene units per PDF point, stored as raster_scale in saved sessions."""
        return self._zoom

    def navigation_position(self):
        self._flush_pending_render()
        viewport = self.viewport().rect()
        center = self.mapToScene(viewport.center())
        return ViewPosition(
            self._current_page, self.view_scale(), self.horizontalScrollBar().value(),
            self.verticalScrollBar().value(), self._fit_mode, (center.x(), center.y()),
            (viewport.width(), viewport.height()),
        )

    def restore_navigation_position(self, position):
        self._scroll_placement_token += 1
        self._fit_mode = position.fit_mode
        self.setTransform(QTransform.fromScale(position.zoom, position.zoom))
        viewport = self.viewport().size()
        if (viewport.width(), viewport.height()) == position.viewport:
            self.horizontalScrollBar().setValue(position.horizontal)
            self.verticalScrollBar().setValue(position.vertical)
        else:
            self.centerOn(*position.center)
        self.zoom_changed.emit()

    def center_pdf_destination(self, point):
        self._scroll_placement_token += 1
        if not isinstance(point, QPointF):
            point = QPointF(*point)
        self.centerOn(point.x() * self._zoom, point.y() * self._zoom)

    def set_view_scale(self, scale: float):
        """Put the view back at a remembered zoom.

        Deliberately does not touch `_fit_mode`: session restore applies the
        saved fit when there was one and this when there was not, and a caller
        that wants both would be asking for two different things.
        """
        if scale <= 0:
            return
        self.resetTransform()
        self.scale(scale, scale)
        self._clamp_zoom_to_min()
        self.zoom_changed.emit()

    def _apply_fit_if_active(self):
        """Called after page load or resize. Re-applies the view mode if one is
        set, so a fit survives a page turn and a window resize."""
        fn = FIT_MODES.get(self._fit_mode)
        if fn is not None:
            fn(self)
        self.zoom_changed.emit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply_fit_if_active()

    def _apply_style_change(self, items, fn, text: str):
        before = [(item, style_snapshot(item)) for item in items]
        for item in items:
            fn(item)
        after = [(item, style_snapshot(item)) for item in items]
        if before != after:
            self._push(StyleCommand(self, before, after, text))
            self.annotation_changed.emit()
        self._on_selection_changed()

    def _selected_of_type(self, kinds):
        return [item for item in self._scene.selectedItems() if isinstance(item, kinds)]

    def set_stroke_color(self, color: QColor):
        items = self._selected_of_type((RectAnnotationItem, LineAnnotationItem, HighlightItem))

        def apply(item):
            item.set_stroke_color(color)
            if isinstance(item, RectAnnotationItem) and not item._line_width:
                item.set_line_width(2.0)

        if not self._scene.selectedItems():
            if self._tool in ("line", "arrow"):
                self._line_color = QColor(color)
            else:
                self._stroke_color = QColor(color)
                self._line_width = self._line_width or 2.0
        self._apply_style_change(items, apply, "Change border color")

    def set_fill_color(self, color: QColor):
        if not self._scene.selectedItems():
            self._fill_color = QColor(color)
            self._fill_enabled = True
        items = self._selected_of_type(RectAnnotationItem)
        self._apply_style_change(items, lambda item: item.set_fill_color(color), "Change fill color")

    def preview_opacity(self, opacity):
        if not self._opacity_preview_items:
            kinds = (RectAnnotationItem, LineAnnotationItem, HighlightItem)
            self._opacity_preview_items = tuple(self._selected_of_type(kinds))
        for item in self._opacity_preview_items:
            item.preview_opacity(opacity)

    def _clear_opacity_preview(self):
        for item in self._opacity_preview_items:
            item.preview_opacity(None)
        self._opacity_preview_items = ()

    def set_opacity(self, opacity: float):
        self._clear_opacity_preview()
        if not self._scene.selectedItems():
            if self._tool in ("line", "arrow"):
                self._line_opacity = opacity
            else:
                self._opacity = opacity
        items = self._selected_of_type((RectAnnotationItem, LineAnnotationItem, HighlightItem))
        self._apply_style_change(items, lambda item: item.set_opacity(opacity), "Change opacity")

    def set_fill_enabled(self, enabled: bool):
        if not self._scene.selectedItems():
            self._fill_enabled = enabled
        items = self._selected_of_type(RectAnnotationItem)
        self._apply_style_change(items, lambda item: item.set_fill(enabled, self._fill_color), "Toggle fill")

    def clear_border(self):
        items = self._selected_of_type(RectAnnotationItem)
        if not self._scene.selectedItems() and self._tool == "rect":
            self._line_width = 0.0
        self._apply_style_change(items, lambda item: item.set_line_width(0.0), "Remove border")

    def set_line_width(self, width: float):
        items = self._selected_of_type((RectAnnotationItem, LineAnnotationItem))
        if not self._scene.selectedItems():
            if self._tool in ("line", "arrow"):
                self._standalone_line_width = max(0.5, width)
            else:
                self._line_width = width

        def apply(item):
            item.set_line_width(max(0.5, width) if isinstance(item, LineAnnotationItem) else width)

        self._apply_style_change(items, apply, "Change line weight")

    def set_font_size(self, size: int):
        if not self._scene.selectedItems():
            if self._tool == "rect":
                self._rect_font_size = size
            else:
                self._font_size = size
        items = self._selected_of_type((RectAnnotationItem, HighlightItem, TextAnnotationItem))
        self._apply_style_change(items, lambda item: item.set_font_size(size), "Change font size")

    def set_font_color(self, color: QColor):
        if not self._scene.selectedItems():
            if self._tool == "rect":
                self._rect_font_color = QColor(color)
            else:
                self._font_color = QColor(color)
        items = self._selected_of_type((RectAnnotationItem, HighlightItem, TextAnnotationItem))
        self._apply_style_change(items, lambda item: item.set_font_color(color), "Change text color")

    def apply_style_preset(self, candidate):
        """Apply a saved appearance without copying geometry or label contents."""
        try:
            preset = normalize_preset(candidate)
        except (TypeError, ValueError):
            return False
        selected = self._selected_of_type(AnnotationBase)
        kinds = {item.ann_type for item in selected} if selected else {self._tool}
        kind = preset["kind"]
        if preset_family(kinds) != kind:
            return False

        style = preset["style"]
        stroke = QColor(style["stroke_color"]) if style.get("stroke_color") is not None else None
        fill = QColor(style["fill_color"]) if style.get("fill_color") is not None else None
        color = QColor(style["font_color"]) if kind in {"rect", "text"} else None
        self._clear_opacity_preview()
        if not selected:
            if kind == "rect":
                if stroke is not None:
                    self._stroke_color = stroke
                if fill is not None:
                    self._fill_color = fill
                self._fill_enabled = fill is not None
                self._line_width = style["line_width"]
                self._opacity = style["opacity"]
                self._rect_font_size = style["font_size"]
                self._rect_font_color = color
            elif kind == "line":
                self._line_color = stroke
                self._standalone_line_width = style["line_width"]
                self._line_opacity = style["opacity"]
            else:
                self._font_size = style["font_size"]
                self._font_color = color
            self._on_selection_changed()
            return True

        def apply(item):
            if kind in {"rect", "line"}:
                if stroke is not None:
                    item.set_stroke_color(stroke)
                item.set_line_width(style["line_width"])
                item.set_opacity(style["opacity"])
            if kind == "rect":
                if fill is None:
                    item.set_fill(False, QColor())
                else:
                    item.set_fill_color(fill)
            if kind in {"rect", "text"}:
                item.set_font_size(style["font_size"])
                item.set_font_color(color)

        self._apply_style_change(selected, apply, f"Apply style {preset['name']}")
        return True

    def edit_selected_label(self):
        items = self._selected_of_type((RectAnnotationItem, HighlightItem, TextAnnotationItem))
        if len(items) == 1:
            self._edit_annotation_label(items[0])

    def _edit_annotation_label(self, item):
        text, ok = QInputDialog.getMultiLineText(self, "Edit annotation text", "Text", item.text)
        if not ok or text == item.text:
            return

        def apply(annotation):
            annotation.text = text
            if isinstance(annotation, TextAnnotationItem):
                annotation.setPlainText(text)
            annotation.update()

        self._apply_style_change([item], apply, "Edit text")

    def delete_selected(self):
        items = [i for i in self._scene.selectedItems() if isinstance(i, AnnotationBase)]
        if not items:
            return
        for item in items:
            self._detach_item(item)
        self._push(RemoveItemsCommand(self, items))
        self.annotation_changed.emit()

    def copy_selected(self):
        """Copy: annotations to the in-app clipboard, else page text to the system one.

        Annotations win when both are selected, because this clipboard is what
        Ctrl+V pastes from and changing that would be a regression. With nothing
        selected on the page, a text selection goes to the SYSTEM clipboard,
        which is the point of the whole feature: getting a tag number out of a
        drawing and into PIMS.

        Returns the number of ANNOTATIONS taken, so a text copy answers 0 and
        the caller's "copied N object(s)" status stays true.
        """
        selected = [i for i in self._scene.selectedItems() if isinstance(i, AnnotationBase)]
        if not selected and self.copy_text_selection():
            return 0
        self._clipboard_items = [i.clone() for i in selected]
        if selected:
            self._flash(selected)
        return len(self._clipboard_items)

    def _flash(self, items):
        """Briefly pulse an outline around items to confirm a copy (no text popup)."""
        self._flash_items = list(items)
        self._flash_step = 0
        self._flash_timer.start()
        self.viewport().update()

    def _on_flash_tick(self):
        self._flash_step += 1
        if self._flash_step >= self._flash_total:
            self._flash_timer.stop()
            self._flash_items = []
        self.viewport().update()

    def drawForeground(self, painter: QPainter, rect: QRectF):
        super().drawForeground(painter, rect)
        if not self._flash_items:
            return
        frac = 1.0 - (self._flash_step / self._flash_total)  # 1 → 0 as it fades
        margin = 3 + self._flash_step * 2                     # expands outward
        col = QColor(self._accent)
        col.setAlphaF(max(0.0, frac))
        painter.save()
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(col, 2.5))
        for it in self._flash_items:
            if it.scene() is None or not it.isVisible():
                continue
            r = it.sceneBoundingRect().adjusted(-margin, -margin, margin, margin)
            painter.drawRoundedRect(r, 4, 4)
        painter.restore()

    def has_clipboard_items(self) -> bool:
        return bool(self._clipboard_items)

    def paste_clipboard_items(self):
        """Paste copied annotations onto the current page, offset slightly, and select them."""
        if not self._clipboard_items or not self._doc:
            return
        offset = 12.0
        view_rect = self.mapToScene(self.viewport().rect()).boundingRect()
        pasted = []
        for src in self._clipboard_items:
            clone = src.clone()
            clone.page_num = self._current_page
            clone.setPos(clone.pos() + QPointF(offset, offset))
            # If the pasted item lands off-screen, center it in the current view
            item_scene_rect = clone.mapToScene(clone.boundingRect()).boundingRect()
            if not view_rect.intersects(item_scene_rect):
                scene_center = clone.mapToScene(clone.boundingRect().center())
                shift = view_rect.center() - scene_center
                clone.setPos(clone.pos() + shift)
            self._attach_item(clone)
            pasted.append(clone)
        self._scene.clearSelection()
        for it in pasted:
            it.setSelected(True)
        self._push(AddItemsCommand(self, pasted, "Paste"))
        self.annotation_changed.emit()

    def _ordered_annotations(self, page_num: int) -> list:
        return sorted(self._page_annotations.get(page_num, []), key=lambda item: item.zValue())

    def _change_layer_order(self, to_front: bool):
        items = self._ordered_annotations(self._current_page)
        selected = [item for item in items if item.isSelected()]
        rest = [item for item in items if not item.isSelected()]
        order = rest + selected if to_front else selected + rest
        if order == items:
            return
        before = [(item, item.zValue()) for item in items]
        # Above the page background (-1) and below new items (0).
        after = [(item, (index + 1) / (len(order) + 1) - 1)
                 for index, item in enumerate(order)]
        for item, z in after:
            item.setZValue(z)
        text = "Bring to Front" if to_front else "Send to Back"
        self._push(LayerOrderCommand(self, before, after, text))
        self.annotation_changed.emit()

    def bring_to_front(self):
        self._change_layer_order(to_front=True)

    def send_to_back(self):
        self._change_layer_order(to_front=False)

    def get_all_annotation_dicts(self, page_num: int) -> list:
        return [item.to_annotation_dict(self._zoom) for item in self._ordered_annotations(page_num)]

    # ------------------------------------------------------------------
    # Selection → properties panel sync
    # ------------------------------------------------------------------

    def _on_selection_changed(self):
        self._clear_opacity_preview()
        items = self._selected_of_type(AnnotationBase)
        self.selection_changed.emit(self._selection_summary(items) if items else self._markup_defaults())

    def _markup_defaults(self):
        if self._tool == "rect":
            return {
                "stroke_color": self._stroke_color,
                "fill": self._fill_enabled,
                "fill_color": self._fill_color if self._fill_enabled else None,
                "line_width": self._line_width,
                "opacity": self._opacity,
                "font_size": self._rect_font_size,
                "font_color": self._rect_font_color,
            }
        if self._tool in ("line", "arrow"):
            return {"stroke_color": self._line_color, "line_width": self._standalone_line_width,
                    "opacity": self._line_opacity}
        if self._tool == "text":
            return {"font_size": self._font_size, "font_color": self._font_color}
        return {}

    @staticmethod
    def _item_stroke_color(it):
        if isinstance(it, RectAnnotationItem):
            return it._stroke
        if isinstance(it, (LineAnnotationItem, HighlightItem)):
            return it._color
        return None

    @staticmethod
    def _item_font_color(it):
        # A text label's own color IS its text color.
        if isinstance(it, TextAnnotationItem):
            return it._color
        return getattr(it, "_font_color", None)

    def _selection_summary(self, items) -> dict:
        """Fold each style property across the selection (value if all agree, else None)."""
        if not items:
            return {}

        def fold(getter):
            vals = [v for v in (getter(i) for i in items) if v is not None]
            if not vals:
                return None
            first = vals[0]
            return first if all(v == first for v in vals[1:]) else None

        # Fill on/off is folded over rectangles only (None = mixed or no rects).
        rects = [i for i in items if isinstance(i, RectAnnotationItem)]
        fill_flags = [i._fill is not None for i in rects]
        fill = None
        if fill_flags:
            fill = fill_flags[0] if all(f == fill_flags[0] for f in fill_flags) else None

        return {
            "stroke_color": fold(self._item_stroke_color),
            "fill_color": fold(lambda i: i._fill if isinstance(i, RectAnnotationItem) else None) if fill else None,
            "fill": fill,
            "opacity": fold(lambda i: getattr(i, "_opacity", None)),
            "line_width": fold(lambda i: getattr(i, "_line_width", None)),
            "font_size": fold(lambda i: getattr(i, "_font_size", None)),
            "font_color": fold(self._item_font_color),
            "types": {i.ann_type for i in items},
            "count": len(items),
            "text": getattr(items[0], "text", "") if len(items) == 1 else "",
        }

    # ------------------------------------------------------------------
    # Editable annotation model: JSON round-trip (save → reopen → still editable)
    # ------------------------------------------------------------------

    def _item_to_json(self, item) -> dict | None:
        """Convert one annotation to a JSON-safe dict, or None to skip it.

        Images are skipped: they are baked into page content on save and stay
        editable on reopen via the existing embedded-image "lift" feature.
        """
        d = item.to_annotation_dict(self._zoom)
        t = d.get("type")
        if t == "image":
            return None
        j = {"type": t}
        if "fitz_rect" in d:
            r = d["fitz_rect"]
            j["rect"] = [r.x0, r.y0, r.x1, r.y1]
        if "p1" in d and "p2" in d:
            j["p1"] = [d["p1"].x, d["p1"].y]
            j["p2"] = [d["p2"].x, d["p2"].y]
        if "quads" in d:
            j["quads"] = [[axis for point in quad for axis in (point.x, point.y)]
                          for quad in d["quads"]]
        for k in ("color", "stroke_color", "fill_color", "font_color"):
            if k in d:
                j[k] = list(d[k])
        for k in ("opacity", "line_width", "font_size", "text"):
            if k in d:
                j[k] = d[k]
        return j

    def export_annotation_model(self) -> dict:
        """Serialize every page's editable annotations for embedding in the PDF."""
        pages: dict[str, list] = {}
        for page_num in self._page_annotations:
            items = self._ordered_annotations(page_num)
            out = [j for j in (self._item_to_json(it) for it in items) if j is not None]
            if out:
                pages[str(page_num)] = out
        return {"version": 1, "pages": pages}

    def _item_from_dict(self, j: dict, page_num: int):
        """Rebuild a canvas item from its JSON form (inverse of _item_to_json)."""
        z = self._zoom
        t = j.get("type")

        def col(key, default=(0.0, 0.0, 0.0)):
            v = j.get(key, default)
            return QColor.fromRgbF(float(v[0]), float(v[1]), float(v[2]))

        try:
            if t in ("rect", "highlight"):
                r = j["rect"]
                rect = QRectF(r[0] * z, r[1] * z, (r[2] - r[0]) * z, (r[3] - r[1]) * z)
                opacity = j.get("opacity", 1.0)
                if t == "highlight" and "quads" in j:
                    quads = [tuple(QPointF(q[i] * z, q[i + 1] * z) for i in range(0, 8, 2))
                             for q in j["quads"]]
                    item = TextHighlightItem(quads, col("color"), opacity, page_num)
                elif t == "highlight":
                    item = HighlightItem(rect, col("color"), opacity, page_num)
                else:
                    fill = col("fill_color") if "fill_color" in j else None
                    item = RectAnnotationItem(
                        rect, col("stroke_color"), fill, opacity, page_num,
                        j.get("line_width", 2.0), z,
                    )
                item.text = j.get("text", "")
                item._raster_scale = z
                item._font_size = j.get("font_size", 12)
                if "font_color" in j:
                    item._font_color = col("font_color")
                return item
            if t in ("line", "arrow"):
                p1, p2 = j["p1"], j["p2"]
                line = QLineF(p1[0] * z, p1[1] * z, p2[0] * z, p2[1] * z)
                item_type = ArrowAnnotationItem if t == "arrow" else LineAnnotationItem
                return item_type(
                    line, col("color"), j.get("opacity", 1.0), page_num,
                    j.get("line_width", 2.0), z,
                )
            if t == "text":
                r = j["rect"]
                pos = QPointF(r[0] * z, r[1] * z)
                return TextAnnotationItem(
                    pos, j.get("text", ""), col("color"),
                    j.get("font_size", 12), page_num, z,
                )
        except Exception as e:
            print(f"Reconstruct error ({t}): {e}")
        return None

    def load_annotation_model(self, model: dict) -> bool:
        """Reconstruct all editable items before replacing the PDF appearances."""
        restored = []
        for page_str, items_json in model["pages"].items():
            page_num = int(page_str)
            for data in items_json:
                item = self._item_from_dict(data, page_num)
                if item is None:
                    return False
                restored.append(item)
        for item in restored:
            self._attach_item(item)
        return True

    # ------------------------------------------------------------------
    # Carrying markup to another document (phase 5 of docs/tabs-plan.md)
    # ------------------------------------------------------------------

    def export_page_markup(self, rows: list) -> list:
        """The JSON form of the markup on `rows`, one list per row, in order.

        UNSAVED MARKUP DOES NOT TRAVEL WITH insert_pdf. It is Qt scene items,
        not annotations in the file yet, so a page dragged into another tab
        would arrive blank. This is the seam that carries it, and it is the one
        that already existed: `_item_to_json` is PDF-space and zoom-independent
        precisely so the far end can rebuild at its own zoom.

        Images come back as None from `_item_to_json` and are therefore NOT in
        here. They are baked into the page content instead, before the
        transfer, by `bake_image_items` below.
        """
        out = []
        for row in rows:
            items = self._ordered_annotations(row)
            out.append([j for j in (self._item_to_json(it) for it in items)
                        if j is not None])
        return out

    def build_page_markup(self, exported: list, at: int) -> dict:
        """Rebuild exported markup as items on THIS canvas, filed at `at`+k.

        Returns a {page_index: [items]} fragment for a page command to merge
        into the map it restores. The items are constructed but not attached:
        `restore_page_annotations` is what puts them in the scene, so redo and
        undo go through exactly one path.
        """
        built: dict = {}
        for k, items_json in enumerate(exported):
            page_num = at + k
            items = [it for it in (self._item_from_dict(j, page_num)
                                   for j in items_json) if it is not None]
            if items:
                built[page_num] = items
        return built

    def bake_image_items(self, doc, rows: list) -> int:
        """Write lifted images on `rows` into the page content, and drop them.

        Lifted images are the one kind of markup the JSON path loses on
        purpose: `_item_to_json` skips them because they are baked into page
        content on save and recovered by the embedded-image lift feature. A
        page moving to another document is saved by nobody in between, so
        without this the image simply vanishes.

        Baking makes it page CONTENT (write_annotations routes an image through
        insert_image, not through an annotation object), so it travels with
        insert_pdf like anything else drawn on the page, and a later
        delete_tagged_annotations in the destination cannot strip it.
        """
        if doc is None:
            return 0
        baked = 0
        for row in rows:
            items = self._page_annotations.get(row, [])
            images = [it for it in items if isinstance(it, ImageAnnotationItem)]
            if not images:
                continue
            dicts = [it.to_annotation_dict(self._zoom) for it in images]
            doc.write_annotations(row, dicts)
            for it in images:
                self._detach_item(it)
            baked += len(images)
        if baked:
            self._invalidate_embedded_scan()
        return baked

    def reload_current_page(self):
        """Re-render the current page (e.g. after stripping baked markup on open)."""
        if self._doc and self._doc.page_count() > 0:
            self._load_page(self._current_page)

    def drop_baked_image_items(self):
        """After a save, image objects have been baked into the page content stream.
        Drop their live overlays so a later save can't bake a second copy, then
        re-render: the baked image still shows (from the content) and stays
        re-liftable. Unlike shape/text markup, images aren't stripped-and-rebuilt
        from the embedded model, so this is what keeps them from duplicating."""
        removed = False
        new_map: dict[int, list] = {}
        for pnum, items in self._page_annotations.items():
            kept = []
            for item in items:
                if isinstance(item, ImageAnnotationItem):
                    if item.scene():
                        self._scene.removeItem(item)
                    removed = True
                else:
                    kept.append(item)
            new_map[pnum] = kept
        self._page_annotations = new_map
        if removed and self._doc and self._doc.page_count() > 0:
            # A pasted-image Add command could otherwise redo a dropped item back
            # in (and re-bake a duplicate); clearing avoids that. Only fires when
            # an image was actually dropped, so shape/text-only sessions keep undo.
            self.clear_own_history()
            self._load_page(self._current_page)

    def reorder_pages(self, new_order: list):
        """Apply a full page permutation: new page i holds old page new_order[i]."""
        new_map: dict[int, list] = {}
        for new_idx, old_idx in enumerate(new_order):
            items = self._page_annotations.get(old_idx, [])
            for item in items:
                item.page_num = new_idx
            if items:
                new_map[new_idx] = items
        self._page_annotations = new_map
        if self._current_page in new_order:
            self._current_page = new_order.index(self._current_page)
        else:
            self._current_page = 0
        if self._doc and self._doc.page_count() > 0:
            self._load_page(self._current_page)

    def grab_current_thumbnail(self, max_width: int) -> QPixmap:
        """Render the current page AS SHOWN (background + live overlays) to a thumbnail.

        Used to keep the left page panel in sync with unsaved edits without flushing
        annotations into the PDF.
        """
        self._flush_pending_render()   # capture the page that is actually landed on
        if not self._bg_item:
            return QPixmap()
        src = self._scene.sceneRect()
        if src.width() <= 0:
            return QPixmap()
        scale = max_width / src.width()
        target = QPixmap(max(1, round(src.width() * scale)),
                         max(1, round(src.height() * scale)))
        target.fill(Qt.GlobalColor.white)
        painter = QPainter(target)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        had_selection = list(self._scene.selectedItems())
        self._scene.clearSelection()       # keep selection handles out of the thumbnail
        self._scene.render(painter, QRectF(target.rect()), src)
        for it in had_selection:
            it.setSelected(True)
        painter.end()
        return target

    def current_page(self) -> int:
        return self._current_page

    def snapshot_page_annotations(self) -> dict:
        """A copy of the per-page annotation map, for a structural page command
        to put back later. The map is copied; the items in it are shared, which
        is the point: an undo restores the same objects, still carrying whatever
        style and geometry they have now."""
        return {pn: list(items) for pn, items in self._page_annotations.items()}

    def restore_page_annotations(self, snapshot: dict, current_page: int):
        """Adopt a snapshot_page_annotations() map wholesale and re-render.

        Structural page edits renumber pages under the markup, so a page command
        restores the whole map rather than trying to patch it: every item is
        re-pointed at the page it is filed under, and anything not in the
        snapshot (markup that belonged to a deleted page) is pulled out of the
        scene. That is what lets item-level undo commands underneath a page
        command still replay against the numbering they were recorded with.
        """
        for items in self._page_annotations.values():
            for item in items:
                if item.scene() is not None:
                    self._scene.removeItem(item)
        self._page_annotations = {pn: list(items) for pn, items in snapshot.items()}
        for pn, items in self._page_annotations.items():
            for item in items:
                item.page_num = pn
                if item.scene() is None:
                    self._scene.addItem(item)
                item.setVisible(False)
        self._cancel_interaction()
        self._embedded_images = None
        self._embedded_images_page = -1
        if self._doc and self._doc.page_count() > 0:
            self._current_page = max(0, min(current_page, self._doc.page_count() - 1))
            self._pending_page = None
            self._load_page(self._current_page)

    def remove_page_annotations(self, page_num: int):
        for item in self._page_annotations.get(page_num, []):
            if item.scene():
                self._scene.removeItem(item)
        new_map: dict[int, list] = {}
        for pnum, items in self._page_annotations.items():
            if pnum == page_num:
                continue
            new_pnum = pnum - 1 if pnum > page_num else pnum
            for item in items:
                item.page_num = new_pnum
            new_map[new_pnum] = items
        self._page_annotations = new_map
        if self._current_page > page_num:
            self._current_page -= 1
        elif self._current_page == page_num:
            self._current_page = max(0, page_num - 1)

    # ------------------------------------------------------------------
    # Handle helpers
    # ------------------------------------------------------------------

    def _rect_corners_in_scene(self, item: AnnotationItem):
        r = item.rect()
        tl = item.mapToScene(r.topLeft())
        tr = item.mapToScene(r.topRight())
        bl = item.mapToScene(r.bottomLeft())
        left = min(tl.x(), bl.x())
        right = max(tr.x(), item.mapToScene(r.bottomRight()).x())
        top = min(tl.y(), tr.y())
        bottom = max(bl.y(), item.mapToScene(r.bottomRight()).y())
        return left, top, right, bottom, (left + right) / 2, (top + bottom) / 2

    def _handle_size_scene(self) -> float:
        """Handle size in scene coordinates: constant in screen pixels at any zoom."""
        m11 = self.transform().m11()
        return HANDLE_SIZE / m11 if m11 > 0 else HANDLE_SIZE

    def _get_handles_for_item(self, item: AnnotationItem) -> dict[str, QRectF]:
        l, t, r, b, cx, cy = self._rect_corners_in_scene(item)
        hs = self._handle_size_scene()

        def h(x, y): return QRectF(x - hs / 2, y - hs / 2, hs, hs)

        return {
            "tl": h(l, t), "t": h(cx, t), "tr": h(r, t),
            "r":  h(r, cy),
            "br": h(r, b), "b": h(cx, b), "bl": h(l, b),
            "l":  h(l, cy),
        }

    def _get_line_handles(self, item: LineAnnotationItem) -> dict[str, QRectF]:
        hs = self._handle_size_scene()
        ln = item.line()
        p1s = item.mapToScene(ln.p1())
        p2s = item.mapToScene(ln.p2())

        def h(p): return QRectF(p.x() - hs / 2, p.y() - hs / 2, hs, hs)

        return {"p1": h(p1s), "p2": h(p2s)}

    def _get_text_handles(self, item: TextAnnotationItem) -> dict[str, QRectF]:
        """The four corner handles a selected text label paints, as hit targets.

        These used to be painted and never tested for, so a label looked
        resizable and was not. The corners here are read from the same
        scene_text_rect the item paints from, so what you see is what you can
        grab.
        """
        r = item.scene_text_rect()
        hs = self._handle_size_scene()

        def h(x, y): return QRectF(x - hs / 2, y - hs / 2, hs, hs)

        return {
            "tl": h(r.left(), r.top()), "tr": h(r.right(), r.top()),
            "bl": h(r.left(), r.bottom()), "br": h(r.right(), r.bottom()),
        }

    def _handle_at(self, scene_pos: QPointF):
        for item in self._scene.selectedItems():
            if isinstance(item, AnnotationItem) and not isinstance(item, TextHighlightItem):
                for name, rect in self._get_handles_for_item(item).items():
                    if rect.contains(scene_pos):
                        return item, name
            elif isinstance(item, LineAnnotationItem):
                for name, rect in self._get_line_handles(item).items():
                    if rect.contains(scene_pos):
                        return item, name
            elif isinstance(item, TextAnnotationItem):
                for name, rect in self._get_text_handles(item).items():
                    if rect.contains(scene_pos):
                        return item, name
        return None, None

    # Drag one corner, and the one diagonally opposite is what stays put.
    _TEXT_ANCHOR = {"tl": "br", "tr": "bl", "bl": "tr", "br": "tl"}

    @staticmethod
    def _corner_of(rect: QRectF, name: str) -> QPointF:
        return {
            "tl": rect.topLeft(), "tr": rect.topRight(),
            "bl": rect.bottomLeft(), "br": rect.bottomRight(),
        }[name]

    def _resize_text(self, scene_pos: QPointF):
        """Scale a text label's FONT by dragging one of its corners.

        Why the font and not a box. A label has no box of its own: it is
        exactly as wide and as tall as its text at its current size. Font size
        is also the only thing here that survives the round trip, it goes into
        the embedded annotation model and straight onto the PDF freetext
        annotation as `fontsize`, so a bigger drag gives a bigger label in the
        saved file too. A wrap width would not: nothing persists it, and
        reflowing at a fixed size could only ever answer a horizontal drag,
        which would leave the vertical half of every corner doing nothing.

        This is the same edit the toolbar's font-size box already makes, so it
        inherits its undo (ResizeCommand over a geometry_snapshot) and its
        clamps, and adds no new way for the geometry to go wrong.
        """
        item = self._resize_item
        handle = self._resize_handle
        orig = self._resize_orig_rect
        if orig is None or self._resize_orig_font is None:
            return
        anchor_name = self._TEXT_ANCHOR.get(handle)
        if anchor_name is None:
            return

        anchor = self._corner_of(orig, anchor_name)
        v0 = self._corner_of(orig, handle) - anchor
        span = v0.x() * v0.x() + v0.y() * v0.y()
        if span <= 0:
            return
        v1 = scene_pos - anchor
        # Project the drag onto the label's original diagonal. Taking the raw
        # distance instead would grow the type when you slid sideways off the
        # diagonal, which reads as the label fighting the cursor.
        scale = (v1.x() * v0.x() + v1.y() * v0.y()) / span

        size = int(round(self._resize_orig_font * scale))
        size = max(MIN_FONT_SIZE, min(MAX_FONT_SIZE, size))
        if size != item._font_size:
            item.set_font_size(size)

        # The label always grows down and right from its own origin, so pin the
        # anchor corner back where the drag started by moving the item.
        item.setPos(anchor - self._corner_of(item.text_rect(), anchor_name))
        item.update()

    def _handle_cursor(self, handle: str) -> Qt.CursorShape:
        if handle in ("tl", "br"):
            return Qt.CursorShape.SizeFDiagCursor
        if handle in ("tr", "bl"):
            return Qt.CursorShape.SizeBDiagCursor
        if handle in ("t", "b"):
            return Qt.CursorShape.SizeVerCursor
        if handle in ("l", "r"):
            return Qt.CursorShape.SizeHorCursor
        return Qt.CursorShape.SizeAllCursor  # p1, p2

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _render_pending_page(self):
        self._page_timer.stop()
        if self._pending_page is None:
            return
        page = self._pending_page
        self._pending_page = None
        self._load_page(page)

    def _flush_pending_render(self):
        """Force any debounced page render to happen now, before hit-testing,
        thumbnail grabs, or structural ops that read back the rendered page."""
        if self._pending_page is not None:
            self._render_pending_page()

    def _begin_active_render(self):
        if self._smooth_on:
            self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
            self._smooth_on = False

    def _end_active_render(self):
        if not self._smooth_on:
            self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            self._smooth_on = True
            self.viewport().update()

    def _update_edge_autoscroll(self, vp_pos):
        """Start/adjust/stop edge autoscroll based on cursor proximity to a viewport
        edge (within 40px). Shared by the drag-move and draw paths in mouseMoveEvent,
        which need byte-identical behaviour."""
        vp = self.viewport()
        edge = 40
        ax = ay = 0
        if vp_pos.x() < edge:
            ax = -max(2, int((edge - vp_pos.x()) * 0.3))
        elif vp_pos.x() > vp.width() - edge:
            ax = max(2, int((vp_pos.x() - (vp.width() - edge)) * 0.3))
        if vp_pos.y() < edge:
            ay = -max(2, int((edge - vp_pos.y()) * 0.3))
        elif vp_pos.y() > vp.height() - edge:
            ay = max(2, int((vp_pos.y() - (vp.height() - edge)) * 0.3))
        self._autoscroll_dx, self._autoscroll_dy = ax, ay
        if ax or ay:
            if not self._autoscroll_timer.isActive():
                self._autoscroll_timer.start()
        else:
            self._autoscroll_timer.stop()

    def _do_autoscroll(self):
        if not self._drag_items and not self._drawing:
            self._autoscroll_timer.stop()
            return
        self.horizontalScrollBar().setValue(
            self.horizontalScrollBar().value() + self._autoscroll_dx)
        self.verticalScrollBar().setValue(
            self.verticalScrollBar().value() + self._autoscroll_dy)

    def _mark_interacting(self):
        """Drop to fast (nearest-neighbour) scaling during motion; a short idle
        timer restores smooth scaling and repaints crisply once motion stops.
        Covers drawing, dragging, resizing, marquee, keyboard nudge and zoom."""
        self._begin_active_render()
        self._settle_timer.start(SETTLE_MS)

    def _ensure_embedded_images(self) -> list:
        """The embedded-image scan is deferred off the page-load path; compute it
        on first use for the current page (recompute if the page changed)."""
        if (self._embedded_images is None
                or self._embedded_images_page != self._current_page):
            self._embedded_images = self._compute_embedded_images(self._current_page)
            self._embedded_images_page = self._current_page
        return self._embedded_images

    def _load_page(self, page_num: int):
        # Search overlays belong to the page they were computed for; drop them
        # on any (re)load; the search bar re-applies for the new page. A text
        # selection is the same kind of thing, except nothing re-applies it: the
        # words it names are this page's, so it goes and does not come back.
        self.clear_search_hits()
        self.clear_text_selection()
        self._forget_page_words()
        self._draw_page_background(page_num)

        # Defer the embedded-image scan; computed lazily on first interaction.
        self._embedded_images = None
        self._embedded_images_page = page_num

        for item in self._page_annotations.get(page_num, []):
            if item.scene() is None:
                self._scene.addItem(item)
            item.setVisible(True)

        self._apply_pending_scroll()
        self._apply_fit_if_active()
        self.page_loaded.emit(page_num)

    def _draw_page_background(self, page_num: int):
        self._page_detail.reset()
        raster_scale = self._doc.page_raster_scale(page_num)
        pixmap = self._doc.render_page_cached(page_num, raster_scale)
        if self._bg_item is None:
            self._bg_item = PageBackgroundItem(pixmap, self.viewport())
            self._scene.addItem(self._bg_item)
            self._bg_item.setZValue(-1)
            self._bg_item.setShapeMode(QGraphicsPixmapItem.ShapeMode.BoundingRectShape)
            self._bg_item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        else:
            self._bg_item.setPixmap(pixmap)
        page_width, page_height = self._doc.get_page_size(page_num)
        scene_width, scene_height = page_width * self._zoom, page_height * self._zoom
        if not pixmap.isNull():
            self._bg_item.setTransform(QTransform.fromScale(
                scene_width / pixmap.width(), scene_height / pixmap.height()))
        self._scene.setSceneRect(0, 0, scene_width, scene_height)
        self._page_detail.viewport_changed()

    def _apply_pending_scroll(self):
        """Position a continuous-scroll page turn at the top/bottom of the new page.
        Reasserted on the next event-loop tick because the scrollbar range only
        settles after the new scene rect is laid out."""
        if self._pending_scroll_to is None:
            return
        where = self._pending_scroll_to
        self._pending_scroll_to = None
        vbar = self.verticalScrollBar()
        token = self._scroll_placement_token

        def place():
            if token == self._scroll_placement_token:
                vbar.setValue(vbar.minimum() if where == "top" else vbar.maximum())

        place()
        QTimer.singleShot(0, place)

    def _goto_adjacent_page(self, delta: int) -> bool:
        """Turn to the previous/next page (continuous scroll). Returns False at the ends."""
        if not self._doc:
            return False
        target = self._current_page + delta
        if not (0 <= target < self._doc.page_count()):
            return False
        self._pending_scroll_to = "top" if delta > 0 else "bottom"
        self.page_changed.emit(target)   # main window mirrors panel + status
        return True

    def _turn_page_at_edge(self, bar, delta: int) -> bool:
        """Turn a page if `bar` has nothing left to scroll in the `delta` direction.

        delta is +1 for forward (next page) or -1 for back. Returns True when the
        page actually turned, so the caller knows to swallow the event.

        The one place that decides "there is nothing left to scroll, so turn the
        page". Both the wheel and the arrow keys call it, so they cannot end up
        disagreeing about when a page turn happens. A page that fits the viewport
        entirely has minimum() == maximum(), so it turns on the first press.
        """
        return self._at_scroll_edge(bar, delta) and self._goto_adjacent_page(delta)

    @staticmethod
    def _at_scroll_edge(bar, delta: int) -> bool:
        """True when `bar` has nothing left to scroll in the `delta` direction."""
        if delta > 0:
            return bar.value() >= bar.maximum() - _SCROLL_EDGE_TOLERANCE_PX
        return bar.value() <= bar.minimum() + _SCROLL_EDGE_TOLERANCE_PX

    def _arrow_turns_page(self, key, mods, auto_repeat: bool) -> bool:
        """Handle Down/Right/Up/Left as a page turn when the page is scrolled out.

        Down and Right go forward, Up and Left go back, each measured against the
        scrollbar for its own axis: when the page fits, that axis has no scroll
        range and the key pages straight away.

        Auto-repeat never turns a page. Holding an arrow still scrolls the page
        smoothly (Qt's own repeat handling does that); it just stops at the edge
        instead of flipping through pages faster than anyone can read them. A
        deliberate fresh press turns the page.
        """
        if auto_repeat or mods != Qt.KeyboardModifier.NoModifier:
            return False
        delta = _PAGE_TURN_ARROWS.get(key)
        if delta is None:
            return False
        vertical = key in (Qt.Key.Key_Up, Qt.Key.Key_Down)
        bar = self.verticalScrollBar() if vertical else self.horizontalScrollBar()
        return self._turn_page_at_edge(bar, delta)

    def _compute_embedded_images(self, page_num: int) -> list:
        """List (xref, PDF-coord Rect) for every raster image currently drawn on the page.

        Uses get_images(), which stops reporting an image once it has been redacted
        out (i.e. once lifted), so lifted images never reappear here.
        """
        out = []
        if not self._doc or not self._doc.doc or page_num >= self._doc.page_count():
            return out
        try:
            page = self._doc.doc[page_num]
            for img in page.get_images(full=True):
                xref = img[0]
                for r in page.get_image_rects(xref):
                    if r.width > 3 and r.height > 3:
                        out.append((xref, fitz.Rect(r)))
        except Exception as e:
            print(f"Embedded-image scan error: {e}")
        return out

    def _internal_link_at(self, scene_pos):
        if self._pending_page is not None or not self._doc or not self._doc.doc:
            return None
        if self._page_links is None:
            self._page_links = []
            page_count = self._doc.page_count()
            try:
                links = self._doc.doc[self._current_page].get_links()
            except (RuntimeError, ValueError):
                links = ()
            for link in links:
                target = Destination.from_pdf(link, page_count)
                bounds = link.get("from")
                if target is None or not isinstance(bounds, fitz.Rect) or bounds.is_empty or bounds.is_infinite:
                    continue
                rect = QRectF(bounds.x0 * self._zoom, bounds.y0 * self._zoom,
                              bounds.width * self._zoom, bounds.height * self._zoom)
                self._page_links.append((rect, target))
        return next((target for rect, target in self._page_links if rect.contains(scene_pos)), None)

    def _annotation_at(self, scene_pos: QPointF):
        for item in self._scene.items(scene_pos):
            if isinstance(item, AnnotationBase):
                return item
        return None

    def _embedded_image_at(self, scene_pos: QPointF):
        """Return (xref, fitz.Rect) of the smallest embedded image under scene_pos, or None.

        Smallest-area wins so a small image on top of a full-page background is the one
        you grab (a scanned page that is one big image still lifts as a whole, by design).
        """
        if self._zoom <= 0 or not self._doc or not self._doc.doc:
            return None
        page = self._doc.doc[self._current_page]
        # get_image_rects() returns rects in the page's UNROTATED user space, but
        # scene_pos is in rendered/displayed pixels. page.rotation_matrix is the
        # mapping from unrotated user space to the rendered (visible, post-rotation)
        # image for EVERY page, rot=0 included. We previously used
        # transformation_matrix (a pure y-flip) on rot=0 pages, which double-flipped
        # these rects vertically and put the hit region on the OPPOSITE side of the
        # image from where it draws. Verified against ground truth (pixels that change
        # when an image's placement is removed): rotation_matrix matches the true draw
        # rect on all pages (rot=0 and rot=270); transformation_matrix never does.
        disp = page.rotation_matrix
        pdf_to_px = disp * fitz.Matrix(self._zoom, self._zoom)
        pw, ph = self._doc.get_page_size(self._current_page)
        page_area = (pw * self._zoom) * (ph * self._zoom)
        best, best_area = None, None
        for xref, r in self._ensure_embedded_images():
            dr = fitz.Rect(r) * pdf_to_px
            dr.normalize()
            if dr.x0 <= scene_pos.x() <= dr.x1 and dr.y0 <= scene_pos.y() <= dr.y1:
                area = dr.width * dr.height
                # Skip a near-full-page raster (a whole drawing scanned as one
                # image): it's the page background, not a liftable element, and
                # lifting it was the cause of the "page turns into a flipped copy" bug.
                if page_area > 0 and area >= 0.9 * page_area:
                    continue
                if best_area is None or area < best_area:
                    best, best_area = (xref, r), area
        return best

    def _lift_embedded_image(self, xref: int, fitz_rect):
        """Convert an embedded image into a movable/resizable object.

        Removes only this instance from the page (redaction over its rect, images only),
        re-renders the background, and drops an ImageAnnotationItem in its place.
        Returns the new item, or None on failure.
        """
        page_num = self._current_page
        doc = self._doc.doc
        z = self._zoom
        page = doc[page_num]

        # Grab the exact pixels currently shown for this image, straight from the
        # rendered page, so the lifted object keeps the page's orientation. PDFs
        # often place an image with a vertically-flipped matrix; re-inserting the raw
        # extracted bytes un-flipped is what made a lifted raster look rotated 180°.
        # Cropping the render sidesteps the placement transform entirely.
        # fitz_rect is in the page's unrotated user space; convert to pixel coords
        # via page.rotation_matrix, which maps unrotated user space to the rendered
        # (visible) image for every page, rot=0 and rotated alike. Using
        # transformation_matrix (a y-flip) here mis-placed the crop vertically on
        # rot=0 pages, mirroring the lifted cutout to the opposite side. Must match
        # the same mapping _embedded_image_at uses for the hit-test.
        disp = page.rotation_matrix
        pr = fitz.Rect(fitz_rect) * disp * fitz.Matrix(z, z)
        rect = QRectF(pr.x0, pr.y0, pr.width, pr.height)
        pixmap = QPixmap()
        if self._bg_item is not None:
            src = self._bg_item.mapRectFromScene(rect).toAlignedRect()
            if src.isValid():
                pixmap = self._bg_item.pixmap().copy(src)
        if pixmap.isNull():
            try:
                pixmap = QPixmap()
                pixmap.loadFromData(doc.extract_image(xref)["image"])
            except Exception as e:
                print(f"Lift extract failed: {e}")
                return None
            if pixmap.isNull():
                return None

        # Encode what we display (PNG) so a later save re-inserts exactly that:
        # display and saved file stay identical, no flip on round-trip.
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        pixmap.save(buf, "PNG")
        buf.close()
        image_bytes = bytes(buf.data())

        # Snapshot the page content before the removal, so the lift itself can be
        # undone. Only the placement-removal path below is reversible from this;
        # see LiftImageCommand.
        content_before = self._doc.page_content_snapshot(page_num)
        placement_removed = False

        try:
            # Preferred: drop the image's single content-stream placement operator.
            # That removes the image while leaving the background behind it intact:
            # no white hole where it sat (the way a real editor moves an object).
            if self._doc.remove_image_placement(page_num, xref):
                placement_removed = True
            else:
                # Fallback for images that aren't a tight `cm /Name Do` placement:
                # redact PIXELS (blanks only the pixels under the rect, so it never
                # wipes the whole-page background like IMAGE_REMOVE would, but it can
                # leave a hole where the image was).
                page.add_redact_annot(fitz_rect, fill=None)
                page.apply_redactions(
                    images=fitz.PDF_REDACT_IMAGE_PIXELS,
                    text=fitz.PDF_REDACT_TEXT_NONE,
                    graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                )
                self._doc.invalidate_render_page(page_num)
        except Exception as e:
            print(f"Lift image removal failed: {e}")
            return None

        # Background now renders without the lifted image. The placement removal
        # above invalidated this page's cache, so render_page_cached MISSES here
        # (correct, content changed) and re-renders once, then stores the new
        # pixmap. The mid-drag cost is the single unavoidable re-render; what the
        # cache buys is that the NEXT reload of this page (drop_baked_image_items
        # after save, a page-switch back) is free instead of another ~120ms raster.
        self._draw_page_background(page_num)
        item = ImageAnnotationItem(pixmap, image_bytes, rect, page_num)
        self._scene.addItem(item)
        self._page_annotations.setdefault(page_num, []).append(item)
        # We know exactly which xref was just removed; drop it from the existing
        # scan instead of a full get_images + get_image_rects rescan of the page.
        # (get_images would no longer report this xref anyway, so the rescan was
        # pure cost.) A page with many embedded rasters rescanned mid-gesture is
        # avoidable lag; this keeps the post-lift bookkeeping O(images-removed).
        if self._embedded_images is not None and self._embedded_images_page == page_num:
            self._embedded_images = [
                (xr, r) for (xr, r) in self._embedded_images if xr != xref
            ]
        else:
            self._embedded_images = self._compute_embedded_images(page_num)
            self._embedded_images_page = page_num
        self._scene.clearSelection()
        item.setSelected(True)
        # Record the lift so Ctrl+Z puts the image back into the page. Skipped on
        # the redaction fallback, whose pixel wipe a content-stream restore can't
        # reverse; the move that follows a lift is recorded either way, so an
        # accidental drag is always at least recoverable to where the image sat.
        if placement_removed and content_before is not None:
            self._push(LiftImageCommand(
                self, item, page_num, content_before,
                self._doc.page_content_snapshot(page_num)))
        self.annotation_changed.emit()
        return item

    def _paste_from_clipboard(self):
        if not self._doc or self._doc.page_count() == 0:
            return
        qimage = QApplication.clipboard().image()
        if qimage.isNull():
            return
        pixmap = QPixmap.fromImage(qimage)
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        pixmap.save(buf, "PNG")
        buf.close()
        image_bytes = bytes(buf.data())
        center = self.mapToScene(self.viewport().rect().center())
        w, h = float(pixmap.width()), float(pixmap.height())
        max_dim = 600.0
        if w > max_dim or h > max_dim:
            scale = max_dim / max(w, h)
            w, h = w * scale, h * scale
        rect = QRectF(center.x() - w / 2, center.y() - h / 2, w, h)
        item = ImageAnnotationItem(pixmap, image_bytes, rect, self._current_page)
        self._attach_item(item)
        self._scene.clearSelection()
        item.setSelected(True)
        self._push(AddItemsCommand(self, [item], "Paste image"))
        self.annotation_changed.emit()

    def _item_intersects(self, item, rect: QRectF) -> bool:
        """True if an annotation item overlaps rect (touch/intersect semantics)."""
        if isinstance(item, (TextHighlightItem, ArrowAnnotationItem)):
            return item.mapToScene(item.shape()).intersects(rect)
        if isinstance(item, AnnotationItem):
            l, t, r, b, _, _ = self._rect_corners_in_scene(item)
            return rect.intersects(QRectF(l, t, r - l, b - t))
        if isinstance(item, LineAnnotationItem):
            ln = item.line()
            p1 = item.mapToScene(ln.p1())
            p2 = item.mapToScene(ln.p2())
            return rect.intersects(QRectF(p1, p2).normalized().adjusted(-1, -1, 1, 1))
        return rect.intersects(item.sceneBoundingRect())

    # ------------------------------------------------------------------
    # Mouse events
    # ------------------------------------------------------------------

    def mousePressEvent(self, event):
        # Middle-button drag pans from any tool, the way every drawing app does.
        # Taken before the tool check so it works while drawing or selecting.
        if event.button() == Qt.MouseButton.MiddleButton:
            self._mid_pan_last = event.pos()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return

        # Pan tool: the view scrolls and nothing on the page is touched.
        if self._tool == "pan":
            super().mousePressEvent(event)
            return

        # A click can't be acted on until the page it targets is actually rendered.
        self._flush_pending_render()
        scene_pos = self.mapToScene(event.pos())

        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed_link = None
            self._drag_moved = False
            self._drag_total = QPointF(0, 0)
            if self._tool == "select":
                # Third click of a triple, on a word: take the line. Qt sends no
                # triple-click event, so this is the count kept by hand.
                if self._is_triple_click(event) and self.select_line_at(scene_pos):
                    self._last_dbl.invalidate()
                    event.accept()
                    return

                res_item, res_handle = self._handle_at(scene_pos)
                if res_item and res_handle:
                    self._resize_item = res_item
                    self._resize_handle = res_handle
                    self._resize_orig_pos = scene_pos
                    self._resize_before = geometry_snapshot(res_item)
                    if isinstance(res_item, TextAnnotationItem):
                        self._resize_orig_rect = res_item.scene_text_rect()
                        self._resize_orig_font = res_item._font_size
                    elif isinstance(res_item, AnnotationItem):
                        l, t, r, b, _, _ = self._rect_corners_in_scene(res_item)
                        self._resize_orig_rect = QRectF(l, t, r - l, b - t)
                    event.accept()
                    return

                additive = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
                duplicate = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
                item = self._annotation_at(scene_pos)
                if item:
                    self.clear_text_selection()
                    if duplicate:
                        # Clone the whole selection (or just this item if it isn't selected).
                        base = [i for i in self._scene.selectedItems()
                                if isinstance(i, AnnotationBase)]
                        if item not in base:
                            base = [item]
                        self._dup_clones = [i.clone() for i in base]
                        self._scene.clearSelection()
                        for c in self._dup_clones:
                            self._scene.addItem(c)
                            c.setSelected(True)
                        self._duplicating = True
                        self._drag_items = list(self._dup_clones)
                    else:
                        if additive:
                            item.setSelected(not item.isSelected())
                        elif not item.isSelected():
                            self._scene.clearSelection()
                            item.setSelected(True)
                        # else: clicked an already-selected item with no modifier → keep the group
                        self._drag_items = [i for i in self._scene.selectedItems()
                                            if isinstance(i, AnnotationBase)]
                    self._drag_start = scene_pos
                    self._drag_anchor = scene_pos
                    self._drag_applied = QPointF(0, 0)
                else:
                    if event.modifiers() == Qt.KeyboardModifier.NoModifier:
                        link = self._internal_link_at(scene_pos)
                        if link is not None:
                            self._pressed_link = (event.pos(), link)
                    # No annotation here, so a press ON A WORD selects text. Ctrl
                    # is excluded: it means duplicate, and a text selection has
                    # nothing to duplicate. See the section comment above
                    # _text_matrix for why this is the pointer's job and not a
                    # tool of its own.
                    if not duplicate and self._begin_text_selection(scene_pos, additive):
                        event.accept()
                        return
                    self.clear_text_selection()
                    # Empty space begins a marquee on first move.
                    # If the press is over a (sub-page) embedded image, either a
                    # plain click or a drag lifts it into a movable object (handled
                    # on release / on drag-threshold). The near-full-page guard in
                    # _embedded_image_at skips a whole-page scan, so lifting can't
                    # turn the page into a flipped copy.
                    self._press_empty_pos = scene_pos
                    self._press_additive = additive
                    self._lift_candidate = self._embedded_image_at(scene_pos)
                    self._drag_items = []
                    self._drag_start = None

            elif self._tool == "text":
                existing = self._annotation_at(scene_pos)
                if isinstance(existing, TextAnnotationItem):
                    self._edit_annotation_label(existing)
                else:
                    text, ok = QInputDialog.getText(self, "Add Text", "Enter text:")
                    if ok and text.strip():
                        new_item = TextAnnotationItem(
                            scene_pos, text, self._font_color, self._font_size, self._current_page
                        )
                        self._attach_item(new_item)
                        self._scene.clearSelection()
                        new_item.setSelected(True)
                        self._push(AddItemsCommand(self, [new_item], "Add text"))
                        self.annotation_changed.emit()

            elif self._tool in ("rect", "line", "arrow"):
                # Starting a new shape drops any current selection, so you can draw
                # straight over an existing (selected) object without deselecting first.
                self._scene.clearSelection()
                self._drawing = True
                self._draw_start = scene_pos

                if self._tool == "rect":
                    fill = self._fill_color if self._fill_enabled else None
                    self._temp_item = RectAnnotationItem(
                        QRectF(scene_pos, scene_pos),
                        self._stroke_color, fill, self._opacity, self._current_page,
                        self._line_width, self._zoom,
                    )
                    self._temp_item._font_size = self._rect_font_size
                    self._temp_item._font_color = QColor(self._rect_font_color)
                else:
                    item_type = ArrowAnnotationItem if self._tool == "arrow" else LineAnnotationItem
                    self._temp_item = item_type(
                        QLineF(scene_pos, scene_pos),
                        self._line_color, self._line_opacity, self._current_page,
                        self._standalone_line_width, self._zoom,
                    )

                self._scene.addItem(self._temp_item)

        event.accept()

    def mouseMoveEvent(self, event):
        if self._mid_pan_last is not None:
            # Scroll by exactly the distance the cursor travelled, so the page
            # follows the hand rather than lagging behind it.
            delta = event.pos() - self._mid_pan_last
            self._mid_pan_last = event.pos()
            self._pan_view_by(delta.x(), delta.y())
            event.accept()
            return

        if self._tool == "pan":
            super().mouseMoveEvent(event)
            return

        scene_pos = self.mapToScene(event.pos())

        if self._pressed_link is not None:
            start, _ = self._pressed_link
            if (event.pos() - start).manhattanLength() >= QApplication.startDragDistance():
                self._pressed_link = None

        # Any active gesture means the page is moving under the cursor → switch to
        # fast scaling until motion settles.
        if (self._resize_item or self._drag_items or self._drawing
                or self._press_empty_pos is not None or self._text_selecting):
            self._mark_interacting()

        if self._text_selecting:
            # Extend from the anchor to whatever word the cursor is nearest.
            i = self._word_index_at(scene_pos, nearest=True)
            if i is not None and self._text_anchor is not None:
                self._set_text_range(self._text_anchor, i)
            self._update_edge_autoscroll(event.pos())
            event.accept()
            return

        if self._resize_item and self._resize_handle:
            if isinstance(self._resize_item, LineAnnotationItem):
                local_pos = self._resize_item.mapFromScene(scene_pos)
                ln = self._resize_item.line()
                if self._resize_handle == "p1":
                    self._resize_item.setLine(QLineF(local_pos, ln.p2()))
                else:
                    self._resize_item.setLine(QLineF(ln.p1(), local_pos))
                self._resize_item.update()
            elif isinstance(self._resize_item, TextAnnotationItem):
                self._resize_text(scene_pos)
            else:
                total = scene_pos - self._resize_orig_pos
                orig = self._resize_orig_rect
                l, t, r, b = orig.left(), orig.top(), orig.right(), orig.bottom()
                h = self._resize_handle

                if "l" in h: l += total.x()
                if "r" in h: r += total.x()
                if "t" in h: t += total.y()
                if "b" in h: b += total.y()

                # Shift: lock aspect ratio on corner drags
                if (event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                        and h in {"tl", "tr", "br", "bl"}
                        and orig.width() > 0 and orig.height() > 0):
                    aspect = orig.width() / orig.height()
                    new_w = r - l
                    new_h = b - t
                    if abs(new_w / orig.width() - 1) >= abs(new_h / orig.height() - 1):
                        constrained_h = new_w / aspect
                        if "t" in h: t = b - constrained_h
                        else: b = t + constrained_h
                    else:
                        constrained_w = new_h * aspect
                        if "l" in h: l = r - constrained_w
                        else: r = l + constrained_w

                if r - l < 8:
                    if "l" in h: l = r - 8
                    else: r = l + 8
                if b - t < 8:
                    if "t" in h: t = b - 8
                    else: b = t + 8

                p = self._resize_item.pos()
                self._resize_item.setRect(QRectF(l - p.x(), t - p.y(), r - l, b - t))
                self._resize_item.update()

        elif self._drag_items and self._drag_start is not None:
            anchor = self._drag_anchor if self._drag_anchor is not None else self._drag_start
            total = scene_pos - anchor
            # Shift locks the move/duplicate to a straight horizontal or vertical path.
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                if abs(total.x()) >= abs(total.y()):
                    total = QPointF(total.x(), 0.0)
                else:
                    total = QPointF(0.0, total.y())
            delta = total - self._drag_applied
            if delta.x() or delta.y():
                for it in self._drag_items:
                    it.moveBy(delta.x(), delta.y())
                self._drag_applied = total
                self._drag_total = total
                self._drag_moved = True

            # Edge autoscroll: activate when cursor is within 40px of a viewport edge
            self._update_edge_autoscroll(event.pos())

        elif self._press_empty_pos is not None:
            moved = (scene_pos - self._press_empty_pos).manhattanLength()
            if self._lift_candidate is not None:
                # The press is over an embedded image: a deliberate DRAG lifts it
                # into a movable object. We never start a marquee here, and the
                # threshold is well above double-click jitter, so a click/double-click
                # never lifts. (Below the threshold we simply wait.)
                if moved > LIFT_DRAG_THRESHOLD:
                    emb = self._lift_candidate
                    self._lift_candidate = None
                    press_pos = self._press_empty_pos
                    lifted = self._lift_embedded_image(*emb)
                    if lifted:
                        self._press_empty_pos = None
                        self._drag_items = [lifted]
                        self._drag_start = press_pos
                        self._drag_anchor = press_pos
                        delta = scene_pos - press_pos
                        lifted.moveBy(delta.x(), delta.y())
                        self._drag_applied = delta
                        self._drag_total = delta
                        self._drag_moved = True
                        self._mark_interacting()
                    else:
                        # Lift failed → fall back to a marquee from here on.
                        self._lift_candidate = None
                event.accept()
                return
            # Empty space → begin/extend a marquee past a small threshold.
            if self._rubber_item is None and moved > 3:
                self._rubber_item = QGraphicsRectItem()
                self._rubber_item.setPen(
                    QPen(self._accent, 0, Qt.PenStyle.DashLine))
                band = QColor(self._accent)
                band.setAlpha(40)
                self._rubber_item.setBrush(QBrush(band))
                self._rubber_item.setZValue(1000)
                self._scene.addItem(self._rubber_item)
            if self._rubber_item is not None:
                self._rubber_item.setRect(
                    QRectF(self._press_empty_pos, scene_pos).normalized())

        elif self._drawing and self._temp_item and self._draw_start is not None:
            if isinstance(self._temp_item, LineAnnotationItem):
                end = scene_pos
                if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    dx = scene_pos.x() - self._draw_start.x()
                    dy = scene_pos.y() - self._draw_start.y()
                    if abs(dx) >= abs(dy):
                        end = QPointF(scene_pos.x(), self._draw_start.y())
                    else:
                        end = QPointF(self._draw_start.x(), scene_pos.y())
                self._temp_item.setLine(QLineF(self._draw_start, end))
            else:
                end = scene_pos
                if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    delta = scene_pos - self._draw_start
                    side = min(abs(delta.x()), abs(delta.y()))
                    end = self._draw_start + QPointF(copysign(side, delta.x()), copysign(side, delta.y()))
                self._temp_item.setRect(QRectF(self._draw_start, end).normalized())

            # Edge autoscroll while drawing: same logic as during drag
            self._update_edge_autoscroll(event.pos())

        # Update cursor for hover feedback
        if (self._tool == "select" and not self._drawing and not self._drag_items
                and not self._resize_item and self._rubber_item is None):
            res_item, res_handle = self._handle_at(scene_pos)
            if res_item and res_handle:
                self.setCursor(self._handle_cursor(res_handle))
            elif self._annotation_at(scene_pos):
                self.setCursor(Qt.CursorShape.SizeAllCursor)
            elif self._internal_link_at(scene_pos) is not None:
                self.setCursor(Qt.CursorShape.PointingHandCursor)
            elif self._word_index_at(scene_pos) is not None:
                # An I-beam over a word, matching what a press there will do.
                # This is the only advertisement text selection gets, since it
                # has no toolbar button of its own.
                self.setCursor(Qt.CursorShape.IBeamCursor)
            elif self._embedded_image_at(scene_pos) is not None:
                # Hovering a liftable embedded image, including images placed by
                # other apps (e.g. pasted in Acrobat's Edit PDF). A move cursor,
                # the same one an annotation gets, because that is what a drag
                # here does: it lifts the image and MOVES it. This used to show an
                # open hand, which reads as "drag to pan" in every other app and
                # so promised the one thing the gesture does not do. The hand is
                # now the pan tool's alone.
                self.setCursor(Qt.CursorShape.SizeAllCursor)
            else:
                self.setCursor(Qt.CursorShape.ArrowCursor)

        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.MiddleButton and self._mid_pan_last is not None:
            self._mid_pan_last = None
            self._restore_tool_cursor()
            event.accept()
            return

        if self._tool == "pan":
            super().mouseReleaseEvent(event)
            return

        if event.button() == Qt.MouseButton.LeftButton:
            pressed_link = self._pressed_link
            self._pressed_link = None
            if pressed_link is not None and event.modifiers() == Qt.KeyboardModifier.NoModifier:
                start, target = pressed_link
                close_to_press = (event.pos() - start).manhattanLength() < QApplication.startDragDistance()
                if (close_to_press and self._rubber_item is None
                        and self._internal_link_at(self.mapToScene(event.pos())) == target):
                    self._text_selecting = False
                    self._press_empty_pos = None
                    self._lift_candidate = None
                    self._autoscroll_timer.stop()
                    self.clear_text_selection()
                    self._restore_tool_cursor()
                    self.link_activated.emit(target.page, target.point, target.zoom)
                    event.accept()
                    return

            if self._text_selecting:
                # The selection itself stays up; only the drag ends. Nothing is
                # pushed on the undo stack because nothing about the document
                # changed.
                self._text_selecting = False
                self._autoscroll_timer.stop()
                self._restore_tool_cursor()

            elif self._resize_item:
                after = geometry_snapshot(self._resize_item)
                if self._resize_before is not None and after != self._resize_before:
                    self._push(ResizeCommand(
                        self, self._resize_item, self._resize_before, after))
                self._resize_item = None
                self._resize_handle = None
                self._resize_orig_pos = None
                self._resize_orig_rect = None
                self._resize_orig_font = None
                self._resize_before = None
                # Resizing a text label changes its font size, which the
                # toolbar shows. The summary is otherwise only rebuilt when the
                # selection changes, so without this the combo keeps reading
                # the size you started the drag at.
                self._on_selection_changed()
                self.annotation_changed.emit()

            elif self._drag_items:
                if self._duplicating:
                    for c in self._dup_clones:
                        self._page_annotations.setdefault(c.page_num, []).append(c)
                    self._push(AddItemsCommand(self, list(self._dup_clones), "Duplicate"))
                    self.annotation_changed.emit()
                    self._dup_clones = []
                    self._duplicating = False
                elif self._drag_moved:
                    # The selection was moved, so record one undoable step. A drag
                    # that lifted an embedded image out of the page counts too:
                    # the lift is its own command underneath this one, so the
                    # first Ctrl+Z puts the image back where it sat and a second
                    # drops it back into the page.
                    self._push(MoveCommand(
                        self, list(self._drag_items),
                        self._drag_total.x(), self._drag_total.y()))
                    self.annotation_changed.emit()
                self._autoscroll_timer.stop()
                self._drag_items = []
                self._drag_start = None
                self._drag_moved = False
                self._drag_anchor = None
                self._drag_applied = QPointF(0, 0)

            elif self._rubber_item is not None:
                rubber_rect = self._rubber_item.rect()
                self._scene.removeItem(self._rubber_item)
                self._rubber_item = None
                if not self._press_additive:
                    self._scene.clearSelection()
                for it in self._page_annotations.get(self._current_page, []):
                    if self._item_intersects(it, rubber_rect):
                        it.setSelected(True)
                self._press_empty_pos = None
                self._lift_candidate = None

            elif self._press_empty_pos is not None:
                # A plain click (no drag). On an embedded image, grab it: lift
                # into a movable object (already selected) so images placed by
                # other apps are reachable with a click, not just an obscure drag.
                # _embedded_image_at's near-full-page guard keeps a whole-page
                # scan from being lifted, so this can't flip the page.
                # The lift records itself on the undo stack (see LiftImageCommand),
                # so a click that grabs an image by accident is Ctrl+Z-able.
                # A Shift (additive) click never lifts: it preserves the selection.
                if self._lift_candidate is not None and not self._press_additive:
                    self._lift_embedded_image(*self._lift_candidate)
                elif not self._press_additive:
                    self._scene.clearSelection()
                self._press_empty_pos = None
                self._lift_candidate = None

            elif self._drawing and self._temp_item:
                keep = False
                if isinstance(self._temp_item, LineAnnotationItem):
                    keep = self._temp_item.line().length() > 4
                else:
                    r = self._temp_item.rect()
                    keep = r.width() > 4 and r.height() > 4

                if keep:
                    self._page_annotations.setdefault(self._current_page, []).append(self._temp_item)
                    # Leave the new object selected so its color/style can be tweaked
                    # immediately, while the drawing tool stays active for the next shape.
                    self._scene.clearSelection()
                    self._temp_item.setSelected(True)
                    self._push(AddItemsCommand(self, [self._temp_item], "Draw"))
                    self.annotation_changed.emit()
                else:
                    self._scene.removeItem(self._temp_item)

                self._temp_item = None
                self._drawing = False
                self._draw_start = None
                self._autoscroll_timer.stop()

        event.accept()

    def mouseDoubleClickEvent(self, event):
        if self.is_panning():
            super().mouseDoubleClickEvent(event)
            return
        scene_pos = self.mapToScene(event.pos())
        if self._tool == "select":
            item = self._annotation_at(scene_pos)
            if isinstance(item, (TextAnnotationItem, RectAnnotationItem, HighlightItem)):
                self._edit_annotation_label(item)
            else:
                # Not on an annotation: the double-click is aimed at the page's
                # own text. One word, the way it works everywhere else.
                self._text_double_click(event, scene_pos)
        event.accept()

    def _min_zoom_scale(self) -> float:
        """Minimum view scale: page fills the viewport with a 10% buffer.

        Returns 0 (no limit) when no page is loaded or the scene rect is empty.
        """
        sr = self._scene.sceneRect()
        if sr.width() <= 0 or sr.height() <= 0:
            return 0.0
        vp = self.viewport()
        vw, vh = vp.width(), vp.height()
        if vw <= 0 or vh <= 0:
            return 0.0
        return min(vw / sr.width(), vh / sr.height()) * 0.9

    def _clamp_zoom_to_min(self):
        """If the current view scale is below the minimum, zoom back up to it."""
        min_scale = self._min_zoom_scale()
        if min_scale <= 0:
            return
        current = self.transform().m11()
        if current < min_scale:
            # Reset to exactly the minimum scale, keeping anchor at centre.
            self.resetTransform()
            self.scale(min_scale, min_scale)

    def wheelEvent(self, event):
        """Wheel and trackpad, split on which delta the event actually carries.

        A mouse wheel arrives as angleDelta in 120-unit notches and is handled
        exactly as it always was. A trackpad arrives as pixelDelta: many small,
        high-frequency events that Qt's own scroll handling ignores outright and
        that the old page-turn check treated as a full notch each, so a two-
        finger flick flew through the whole document.
        """
        pixels = wheel_pixels(event)
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self._wheel_zoom(event, pixels)
        else:
            self._wheel_scroll(event, pixels)

    def _wheel_zoom(self, event, pixels):
        """Ctrl+wheel zoom, anchored under the cursor.

        The factor is _ZOOM_PER_NOTCH raised to however many notches the event is
        worth, so one mouse click is still exactly 1.15 (or exactly 1/1.15) and a
        trackpad's stream of small deltas zooms smoothly instead of taking a whole
        step each and slamming into the limit.
        """
        if pixels is not None:
            steps = pixels.y() / TRACKPAD_NOTCH_PX
        else:
            steps = event.angleDelta().y() / WHEEL_NOTCH
        if steps == 0:
            event.accept()
            return
        # Two cases rather than one expression so a whole notch lands on 1.15
        # and 1.0 / 1.15 bit for bit, which is what it was before.
        factor = (_ZOOM_PER_NOTCH ** steps if steps > 0
                  else (1.0 / _ZOOM_PER_NOTCH) ** -steps)
        # Re-anchor the zoom under the cursor: scale, then translate the view so
        # the scene point that was under the mouse stays under the mouse.
        cursor_pos = event.position().toPoint()
        before = self.mapToScene(cursor_pos)
        self.scale(factor, factor)
        after = self.mapToScene(cursor_pos)
        delta = after - before
        self.translate(delta.x(), delta.y())
        self._clamp_zoom_to_min()
        if self._fit_mode:
            self._fit_mode = None
            self.fit_mode_broken.emit()
        self.zoom_changed.emit()
        self._mark_interacting()   # fast scaling while zooming, crisp on settle
        event.accept()

    def _wheel_scroll(self, event, pixels):
        """Plain scroll, with the page turn at the edges.

        Continuous scroll: scrolling past the bottom of a page turns to the next
        page (landing at its top); past the top turns back (landing at its
        bottom), like Adobe.
        """
        if pixels is not None:
            # Trackpad. Qt's QAbstractScrollArea reads angleDelta only, so
            # handing a pixel-only event to super() would scroll nothing at all.
            if self._wheel_turns_page(pixels.y(), TRACKPAD_NOTCH_PX):
                event.accept()
                return
            self._mark_interacting()   # fast scaling while panning the page
            scroll_area_by_pixels(self, pixels)
            event.accept()
            return
        if self._wheel_turns_page(event.angleDelta().y(), WHEEL_NOTCH):
            event.accept()
            return
        self._mark_interacting()   # fast scaling while panning the page
        super().wheelEvent(event)

    def _wheel_turns_page(self, dy, notch) -> bool:
        """Turn the page once the wheel has pushed a full notch against the edge.

        `dy` is one event's vertical delta, negative going down/forward. `notch`
        is how much of it counts as one mouse click, so the two devices get
        measured on the same scale.

        A mouse delivers a whole notch in a single event, so it still turns on the
        first click past the edge, exactly as before. A trackpad delivers dozens
        of small events per flick and each one used to turn a page of its own,
        which is what made two fingers unusable. Now the travel accumulates and
        only a notch's worth of it turns a page.

        Travel counts only while the view is already against the edge, and the
        tally resets the moment it is not, so scrolling down a long page never
        arrives at the bottom with a page turn already banked.
        """
        if not dy:
            return False
        direction = 1 if dy < 0 else -1     # scrolling down goes forward
        bar = self.verticalScrollBar()
        if not self._at_scroll_edge(bar, direction):
            self._wheel_turn_accum = 0.0
            self._wheel_turn_dir = 0
            return False
        if direction != self._wheel_turn_dir:
            self._wheel_turn_dir = direction
            self._wheel_turn_accum = 0.0
        self._wheel_turn_accum += abs(dy)
        if self._wheel_turn_accum < notch:
            return False
        self._wheel_turn_accum = 0.0
        return self._turn_page_at_edge(bar, direction)

    def keyPressEvent(self, event):
        key = event.key()
        mods = event.modifiers()

        arrows = {
            Qt.Key.Key_Left: (-1, 0), Qt.Key.Key_Right: (1, 0),
            Qt.Key.Key_Up: (0, -1), Qt.Key.Key_Down: (0, 1),
        }

        if key == Qt.Key.Key_Space and not event.isAutoRepeat():
            # Held space pans; the auto-repeat stream while it is down is ignored
            # so the tool is swapped once, not on every repeat.
            self.begin_space_pan()
            event.accept()
        elif key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.delete_selected()
        elif key == Qt.Key.Key_Escape and self.has_text_selection():
            self.clear_text_selection()
            event.accept()
        elif key == Qt.Key.Key_A and mods & Qt.KeyboardModifier.ControlModifier:
            # Select All means the annotations on this page, as it always has.
            # On a page carrying none it used to mean nothing at all, so that is
            # where selecting the page's text goes: a strict addition, and on a
            # drawing nobody has marked up yet it is the reading everybody wants.
            items = self._page_annotations.get(self._current_page, [])
            for item in items:
                item.setSelected(True)
            if not items:
                self.select_all_text()
        elif key in arrows:
            items = [i for i in self._scene.selectedItems() if isinstance(i, AnnotationBase)]
            if items:
                step = 10 if mods & Qt.KeyboardModifier.ShiftModifier else 1
                dx, dy = arrows[key]
                dx, dy = dx * step, dy * step
                for it in items:
                    it.moveBy(dx, dy)
                self._push(NudgeCommand(self, items, dx, dy))
                self._mark_interacting()
                self.annotation_changed.emit()
            elif self._arrow_turns_page(key, mods, event.isAutoRepeat()):
                # Nothing left to scroll that way, so the arrow paged instead.
                event.accept()
            else:
                super().keyPressEvent(event)
        elif key == Qt.Key.Key_BracketRight and mods & Qt.KeyboardModifier.ControlModifier:
            self.bring_to_front()
        elif key == Qt.Key.Key_BracketLeft and mods & Qt.KeyboardModifier.ControlModifier:
            self.send_to_back()
        else:
            super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            self.end_space_pan()
            event.accept()
            return
        super().keyReleaseEvent(event)


# The view modes the status-bar fit group offers, keyed by the name they are
# stored under. These names match core.settings' view.default_fit_mode values so
# a saved preference and this map never drift apart.
FIT_MODES = {
    "fit_page":   PDFCanvas.fit_page,
    "fit_width":  PDFCanvas.fit_width,
    "fit_height": PDFCanvas.fit_height,
    "actual":     PDFCanvas.actual_size,
}
