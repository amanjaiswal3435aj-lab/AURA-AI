"""Crisp vector QPainter icons for the AURA AI Studio Workspace desktop UI."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap


def render_studio_icon(
    name: str,
    *,
    color: str = "#9DAAB5",
    size: int = 18,
    stroke: float = 1.6,
) -> QIcon:
    """Paint a crisp anti-aliased vector icon onto a HiDPI-friendly QPixmap."""
    scale = 2
    px_size = size * scale
    pixmap = QPixmap(px_size, px_size)
    pixmap.setDevicePixelRatio(float(scale))
    pixmap.fill(Qt.GlobalColor.transparent)

    p = QPainter(pixmap)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(color), stroke, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    s = float(size)

    if name == "dot":
        p.setBrush(QColor(color))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(s * 0.50, s * 0.50), s * 0.30, s * 0.30)
    elif name == "search":
        p.drawEllipse(QPointF(s * 0.44, s * 0.44), s * 0.28, s * 0.28)
        p.drawLine(QPointF(s * 0.65, s * 0.65), QPointF(s * 0.84, s * 0.84))
    elif name == "chat":
        path = QPainterPath()
        path.addRoundedRect(QRectF(s * 0.14, s * 0.18, s * 0.72, s * 0.52), 3.0, 3.0)
        p.drawPath(path)
        p.drawLine(QPointF(s * 0.30, s * 0.70), QPointF(s * 0.22, s * 0.84))
        p.drawLine(QPointF(s * 0.22, s * 0.84), QPointF(s * 0.44, s * 0.70))
    elif name == "knowledge":
        p.drawRoundedRect(QRectF(s * 0.20, s * 0.14, s * 0.60, s * 0.72), 2.5, 2.5)
        p.drawLine(QPointF(s * 0.34, s * 0.36), QPointF(s * 0.66, s * 0.36))
        p.drawLine(QPointF(s * 0.34, s * 0.52), QPointF(s * 0.66, s * 0.52))
        p.drawLine(QPointF(s * 0.34, s * 0.68), QPointF(s * 0.54, s * 0.68))
    elif name == "memory":
        p.drawArc(QRectF(s * 0.16, s * 0.18, s * 0.36, s * 0.64), 90 * 16, 180 * 16)
        p.drawArc(QRectF(s * 0.48, s * 0.18, s * 0.36, s * 0.64), -90 * 16, 180 * 16)
        p.drawLine(QPointF(s * 0.50, s * 0.20), QPointF(s * 0.50, s * 0.80))
        p.drawLine(QPointF(s * 0.32, s * 0.42), QPointF(s * 0.50, s * 0.42))
        p.drawLine(QPointF(s * 0.50, s * 0.58), QPointF(s * 0.68, s * 0.58))
    elif name == "workflows":
        r = s * 0.11
        p.drawEllipse(QPointF(s * 0.26, s * 0.28), r, r)
        p.drawEllipse(QPointF(s * 0.74, s * 0.28), r, r)
        p.drawEllipse(QPointF(s * 0.50, s * 0.74), r, r)
        p.drawLine(QPointF(s * 0.37, s * 0.28), QPointF(s * 0.63, s * 0.28))
        p.drawLine(QPointF(s * 0.31, s * 0.38), QPointF(s * 0.45, s * 0.64))
        p.drawLine(QPointF(s * 0.69, s * 0.38), QPointF(s * 0.55, s * 0.64))
    elif name == "plug":
        p.drawLine(QPointF(s * 0.36, s * 0.20), QPointF(s * 0.36, s * 0.42))
        p.drawLine(QPointF(s * 0.64, s * 0.20), QPointF(s * 0.64, s * 0.42))
        p.drawRoundedRect(QRectF(s * 0.24, s * 0.42, s * 0.52, s * 0.26), 3.0, 3.0)
        p.drawLine(QPointF(s * 0.50, s * 0.68), QPointF(s * 0.50, s * 0.86))
    elif name == "calendar":
        p.drawRoundedRect(QRectF(s * 0.16, s * 0.22, s * 0.68, s * 0.62), 2.5, 2.5)
        p.drawLine(QPointF(s * 0.16, s * 0.42), QPointF(s * 0.84, s * 0.42))
        p.drawLine(QPointF(s * 0.34, s * 0.14), QPointF(s * 0.34, s * 0.28))
        p.drawLine(QPointF(s * 0.66, s * 0.14), QPointF(s * 0.66, s * 0.28))
    elif name == "clipboard":
        p.drawRoundedRect(QRectF(s * 0.20, s * 0.20, s * 0.60, s * 0.66), 2.5, 2.5)
        p.drawRoundedRect(QRectF(s * 0.36, s * 0.12, s * 0.28, s * 0.14), 1.5, 1.5)
        p.drawLine(QPointF(s * 0.34, s * 0.46), QPointF(s * 0.66, s * 0.46))
        p.drawLine(QPointF(s * 0.34, s * 0.62), QPointF(s * 0.58, s * 0.62))
    elif name == "pin":
        p.drawLine(QPointF(s * 0.56, s * 0.22), QPointF(s * 0.78, s * 0.44))
        p.drawLine(QPointF(s * 0.62, s * 0.28), QPointF(s * 0.40, s * 0.50))
        p.drawLine(QPointF(s * 0.72, s * 0.38), QPointF(s * 0.50, s * 0.60))
        p.drawLine(QPointF(s * 0.34, s * 0.46), QPointF(s * 0.54, s * 0.66))
        p.drawLine(QPointF(s * 0.44, s * 0.56), QPointF(s * 0.22, s * 0.78))
    elif name == "lock":
        p.drawRoundedRect(QRectF(s * 0.22, s * 0.46, s * 0.56, s * 0.40), 2.5, 2.5)
        p.drawArc(QRectF(s * 0.32, s * 0.18, s * 0.36, s * 0.40), 0, 180 * 16)
    elif name == "shield_check":
        path = QPainterPath()
        path.moveTo(s * 0.50, s * 0.14)
        path.lineTo(s * 0.80, s * 0.26)
        path.lineTo(s * 0.76, s * 0.60)
        path.quadTo(s * 0.66, s * 0.78, s * 0.50, s * 0.86)
        path.quadTo(s * 0.34, s * 0.78, s * 0.24, s * 0.60)
        path.lineTo(s * 0.20, s * 0.26)
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(QPointF(s * 0.36, s * 0.52), QPointF(s * 0.46, s * 0.62))
        p.drawLine(QPointF(s * 0.46, s * 0.62), QPointF(s * 0.65, s * 0.41))
    elif name == "sparkle":
        path = QPainterPath()
        path.moveTo(s * 0.50, s * 0.14)
        path.quadTo(s * 0.54, s * 0.46, s * 0.86, s * 0.50)
        path.quadTo(s * 0.54, s * 0.54, s * 0.50, s * 0.86)
        path.quadTo(s * 0.46, s * 0.54, s * 0.14, s * 0.50)
        path.quadTo(s * 0.46, s * 0.46, s * 0.50, s * 0.14)
        p.drawPath(path)
    elif name == "volume":
        path = QPainterPath()
        path.moveTo(s * 0.18, s * 0.40)
        path.lineTo(s * 0.34, s * 0.40)
        path.lineTo(s * 0.54, s * 0.22)
        path.lineTo(s * 0.54, s * 0.78)
        path.lineTo(s * 0.34, s * 0.60)
        path.lineTo(s * 0.18, s * 0.60)
        path.closeSubpath()
        p.drawPath(path)
        p.drawArc(QRectF(s * 0.56, s * 0.32, s * 0.22, s * 0.36), -55 * 16, 110 * 16)
        p.drawArc(QRectF(s * 0.60, s * 0.20, s * 0.28, s * 0.60), -55 * 16, 110 * 16)
    elif name == "camera":
        p.drawRoundedRect(QRectF(s * 0.14, s * 0.28, s * 0.72, s * 0.52), 3.0, 3.0)
        p.drawLine(QPointF(s * 0.34, s * 0.28), QPointF(s * 0.40, s * 0.18))
        p.drawLine(QPointF(s * 0.40, s * 0.18), QPointF(s * 0.60, s * 0.18))
        p.drawLine(QPointF(s * 0.60, s * 0.18), QPointF(s * 0.66, s * 0.28))
        p.drawEllipse(QPointF(s * 0.50, s * 0.54), s * 0.15, s * 0.15)
    elif name == "play":
        path = QPainterPath()
        path.moveTo(s * 0.30, s * 0.22)
        path.lineTo(s * 0.78, s * 0.50)
        path.lineTo(s * 0.30, s * 0.78)
        path.closeSubpath()
        p.setBrush(QColor(color))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawPath(path)
    elif name == "pause":
        p.setBrush(QColor(color))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(QRectF(s * 0.28, s * 0.22, s * 0.16, s * 0.56), 1.5, 1.5)
        p.drawRoundedRect(QRectF(s * 0.56, s * 0.22, s * 0.16, s * 0.56), 1.5, 1.5)
    elif name == "stop_square":
        p.setBrush(QColor(color))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(QRectF(s * 0.26, s * 0.26, s * 0.48, s * 0.48), 2.0, 2.0)
    elif name == "settings":
        p.drawEllipse(QPointF(s * 0.50, s * 0.50), s * 0.17, s * 0.17)
        p.drawEllipse(QPointF(s * 0.50, s * 0.50), s * 0.33, s * 0.33)
        for dx, dy in ((0, -0.42), (0, 0.42), (-0.42, 0), (0.42, 0)):
            p.drawLine(
                QPointF(s * (0.50 + dx * 0.76), s * (0.50 + dy * 0.76)),
                QPointF(s * (0.50 + dx), s * (0.50 + dy)),
            )
    elif name == "share":
        r = s * 0.10
        p.drawEllipse(QPointF(s * 0.72, s * 0.24), r, r)
        p.drawEllipse(QPointF(s * 0.26, s * 0.50), r, r)
        p.drawEllipse(QPointF(s * 0.72, s * 0.76), r, r)
        p.drawLine(QPointF(s * 0.35, s * 0.45), QPointF(s * 0.63, s * 0.29))
        p.drawLine(QPointF(s * 0.35, s * 0.55), QPointF(s * 0.63, s * 0.71))
    elif name == "trash":
        p.drawLine(QPointF(s * 0.20, s * 0.28), QPointF(s * 0.80, s * 0.28))
        p.drawLine(QPointF(s * 0.38, s * 0.18), QPointF(s * 0.62, s * 0.18))
        p.drawRoundedRect(QRectF(s * 0.28, s * 0.28, s * 0.44, s * 0.54), 2.0, 2.0)
        p.drawLine(QPointF(s * 0.42, s * 0.42), QPointF(s * 0.42, s * 0.68))
        p.drawLine(QPointF(s * 0.58, s * 0.42), QPointF(s * 0.58, s * 0.68))
    elif name == "info":
        p.drawEllipse(QPointF(s * 0.50, s * 0.50), s * 0.36, s * 0.36)
        p.drawLine(QPointF(s * 0.50, s * 0.46), QPointF(s * 0.50, s * 0.68))
        p.setBrush(QColor(color))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(s * 0.50, s * 0.33), s * 0.055, s * 0.055)
    elif name == "attach":
        path = QPainterPath()
        path.moveTo(s * 0.62, s * 0.26)
        path.lineTo(s * 0.32, s * 0.56)
        path.quadTo(s * 0.22, s * 0.66, s * 0.32, s * 0.76)
        path.quadTo(s * 0.42, s * 0.86, s * 0.52, s * 0.76)
        path.lineTo(s * 0.76, s * 0.52)
        path.quadTo(s * 0.84, s * 0.44, s * 0.76, s * 0.36)
        path.quadTo(s * 0.68, s * 0.28, s * 0.60, s * 0.36)
        path.lineTo(s * 0.40, s * 0.56)
        p.drawPath(path)
    elif name == "mic":
        p.drawRoundedRect(QRectF(s * 0.37, s * 0.14, s * 0.26, s * 0.42), s * 0.13, s * 0.13)
        p.drawArc(QRectF(s * 0.24, s * 0.30, s * 0.52, s * 0.40), 180 * 16, 180 * 16)
        p.drawLine(QPointF(s * 0.50, s * 0.70), QPointF(s * 0.50, s * 0.86))
        p.drawLine(QPointF(s * 0.36, s * 0.86), QPointF(s * 0.64, s * 0.86))
    elif name == "send":
        p.drawLine(QPointF(s * 0.22, s * 0.50), QPointF(s * 0.76, s * 0.50))
        p.drawLine(QPointF(s * 0.54, s * 0.28), QPointF(s * 0.76, s * 0.50))
        p.drawLine(QPointF(s * 0.54, s * 0.72), QPointF(s * 0.76, s * 0.50))
    elif name == "copy":
        p.drawRoundedRect(QRectF(s * 0.34, s * 0.30, s * 0.46, s * 0.52), 2.0, 2.0)
        p.drawLine(QPointF(s * 0.22, s * 0.64), QPointF(s * 0.22, s * 0.20))
        p.drawLine(QPointF(s * 0.22, s * 0.20), QPointF(s * 0.62, s * 0.20))
    elif name == "plus":
        p.drawLine(QPointF(s * 0.50, s * 0.24), QPointF(s * 0.50, s * 0.76))
        p.drawLine(QPointF(s * 0.24, s * 0.50), QPointF(s * 0.76, s * 0.50))
    elif name == "check":
        p.drawLine(QPointF(s * 0.22, s * 0.52), QPointF(s * 0.42, s * 0.72))
        p.drawLine(QPointF(s * 0.42, s * 0.72), QPointF(s * 0.78, s * 0.30))
    elif name == "check_circle":
        p.drawEllipse(QPointF(s * 0.50, s * 0.50), s * 0.36, s * 0.36)
        p.drawLine(QPointF(s * 0.34, s * 0.52), QPointF(s * 0.45, s * 0.63))
        p.drawLine(QPointF(s * 0.45, s * 0.63), QPointF(s * 0.68, s * 0.38))
    elif name == "warning":
        path = QPainterPath()
        path.moveTo(s * 0.50, s * 0.16)
        path.lineTo(s * 0.84, s * 0.80)
        path.lineTo(s * 0.16, s * 0.80)
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(QPointF(s * 0.50, s * 0.40), QPointF(s * 0.50, s * 0.58))
        p.setBrush(QColor(color))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(s * 0.50, s * 0.70), s * 0.045, s * 0.045)
    elif name == "circle":
        p.drawEllipse(QPointF(s * 0.50, s * 0.50), s * 0.34, s * 0.34)
    elif name == "minimize":
        p.drawLine(QPointF(s * 0.24, s * 0.52), QPointF(s * 0.76, s * 0.52))
    elif name == "maximize":
        p.drawRect(QRectF(s * 0.24, s * 0.24, s * 0.52, s * 0.52))
    elif name == "close":
        p.drawLine(QPointF(s * 0.26, s * 0.26), QPointF(s * 0.74, s * 0.74))
        p.drawLine(QPointF(s * 0.74, s * 0.26), QPointF(s * 0.26, s * 0.74))
    elif name == "sun":
        p.setBrush(QColor(color))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(s * 0.50, s * 0.50), s * 0.18, s * 0.18)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(color), 1.35, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        for dx, dy in (
            (0, -1.0),
            (0, 1.0),
            (-1.0, 0),
            (1.0, 0),
            (-0.71, -0.71),
            (0.71, 0.71),
            (-0.71, 0.71),
            (0.71, -0.71),
        ):
            p.drawLine(
                QPointF(s * (0.50 + dx * 0.30), s * (0.50 + dy * 0.30)),
                QPointF(s * (0.50 + dx * 0.42), s * (0.50 + dy * 0.42)),
            )
    elif name == "moon":
        path = QPainterPath()
        path.addEllipse(QPointF(s * 0.50, s * 0.50), s * 0.32, s * 0.32)
        cut = QPainterPath()
        cut.addEllipse(QPointF(s * 0.62, s * 0.40), s * 0.26, s * 0.26)
        p.setBrush(QColor(color))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawPath(path.subtracted(cut))

    p.end()
    return QIcon(pixmap)
