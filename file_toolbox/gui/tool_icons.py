"""首页和导航共用的工具图标。缓存按实际配色区分，切换主题时不复用旧颜色。"""

from functools import lru_cache

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPalette, QPen, QPixmap

# 16×16 逻辑像素的线图标；各平台一致，并跟随系统文字及选中文本颜色。
_ICONS = {
    "home": (((1, 7), (8, 1), (15, 7)), ((3, 6), (3, 14), (13, 14), (13, 6))),
    "search": (
        ((5, 2), (9, 2), (12, 5), (12, 9), (9, 12), (5, 12), (2, 9), (2, 5), (5, 2)),
        ((11, 11), (15, 15)),
    ),
    "star": (
        (
            (8, 1),
            (10, 6),
            (15, 6),
            (11, 9),
            (13, 14),
            (8, 11),
            (3, 14),
            (5, 9),
            (1, 6),
            (6, 6),
            (8, 1),
        ),
    ),
    "navigation": (((2, 3), (14, 3), (14, 13), (2, 13), (2, 3)), ((6, 3), (6, 13))),
    "tasks": (
        ((2, 3), (14, 3), (14, 13), (2, 13), (2, 3)),
        ((4, 8), (7, 8), (8, 5), (10, 10), (11, 8), (12, 8)),
    ),
    "rename": (((2, 11), (11, 2), (14, 5), (5, 14), (2, 14), (2, 11)), ((9, 4), (12, 7))),
    "folder": (((1, 4), (6, 4), (8, 6), (15, 6), (15, 13), (1, 13), (1, 4)),),
    "pdf": (
        ((3, 1), (9, 1), (13, 5), (13, 15), (3, 15), (3, 1)),
        ((9, 1), (9, 5), (13, 5)),
        ((5, 11), (11, 11)),
    ),
    "replace": (
        ((2, 5), (14, 5), (11, 2)),
        ((14, 11), (2, 11), (5, 14)),
    ),
    "calendar": (
        ((2, 4), (14, 4), (14, 14), (2, 14), (2, 4)),
        ((5, 2), (5, 6)),
        ((11, 2), (11, 6)),
        ((2, 8), (14, 8)),
    ),
    "receipt": (
        ((3, 2), (13, 2), (13, 14), (10.5, 12), (8, 14), (5.5, 12), (3, 14), (3, 2)),
        ((5.5, 6), (10.5, 6)),
        ((5.5, 9), (10.5, 9)),
    ),
    "table": (
        ((2, 3), (14, 3), (14, 13), (2, 13), (2, 3)),
        ((7, 3), (7, 13)),
        ((2, 6.5), (14, 6.5)),
        ((2, 10), (14, 10)),
    ),
    "sort": (
        ((2, 4), (10, 4)),
        ((2, 8), (8, 8)),
        ((2, 12), (6, 12)),
        ((10, 9), (12, 12), (15, 9)),
        ((12, 12), (12, 5)),
    ),
    "schedule": (
        ((2, 3), (2, 13), (14, 13)),
        ((4, 5), (9, 5)),
        ((7, 8), (13, 8)),
        ((10, 11), (14, 11)),
    ),
    "documents": (
        ((5, 1), (14, 1), (14, 11), (5, 11), (5, 1)),
        ((2, 5), (2, 14), (11, 14)),
        ((8, 4.5), (11.5, 4.5)),
        ((8, 7.5), (11.5, 7.5)),
    ),
    "markdown": (
        ((1, 3), (15, 3), (15, 13), (1, 13), (1, 3)),
        ((3.5, 10), (3.5, 6), (5.5, 8.5), (7.5, 6), (7.5, 10)),
        ((11, 6), (11, 10.5)),
        ((9, 8.5), (11, 10.5), (13, 8.5)),
    ),
    "document": (
        ((3, 1), (9, 1), (13, 5), (13, 15), (3, 15), (3, 1)),
        ((6, 7), (10, 7)),
        ((6, 10), (10, 10)),
        ((6, 13), (10, 13)),
    ),
    "info": (
        ((8, 1), (13, 3), (15, 8), (13, 13), (8, 15), (3, 13), (1, 8), (3, 3), (8, 1)),
        ((8, 8), (8, 11.5)),
        ((8, 5), (8, 5.2)),
    ),
    "settings": (
        (
            (8, 1),
            (9.5, 3),
            (12, 2.5),
            (13, 5),
            (15, 6),
            (14, 8),
            (15, 10),
            (13, 11),
            (12, 13.5),
            (9.5, 13),
            (8, 15),
            (6.5, 13),
            (4, 13.5),
            (3, 11),
            (1, 10),
            (2, 8),
            (1, 6),
            (3, 5),
            (4, 2.5),
            (6.5, 3),
            (8, 1),
        ),
        (
            (10.5, 8),
            (10, 9.8),
            (8, 10.5),
            (6, 9.8),
            (5.5, 8),
            (6, 6.2),
            (8, 5.5),
            (10, 6.2),
            (10.5, 8),
        ),
    ),
}


def tool_icon(name: str, palette: QPalette) -> QIcon:
    normal = palette.windowText().color().rgba()
    selected = palette.highlightedText().color().rgba()
    return QIcon(_render(name, normal, selected))


@lru_cache(maxsize=64)
def _render(name: str, normal: int, selected: int) -> QIcon:
    icon = QIcon()
    paths = _ICONS.get(name, _ICONS["document"])
    for scale in (1.0, 1.5, 2.0):
        for mode, state, color in (
            (QIcon.Mode.Normal, QIcon.State.Off, normal),
            (QIcon.Mode.Normal, QIcon.State.On, selected),
            (QIcon.Mode.Selected, QIcon.State.Off, selected),
        ):
            pixmap = QPixmap(int(16 * scale), int(16 * scale))
            pixmap.setDevicePixelRatio(scale)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            pen = QPen(QColor.fromRgba(color))
            pen.setWidthF(1.35)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            for path in paths:
                painter.drawPolyline([QPointF(x, y) for x, y in path])
            painter.end()
            icon.addPixmap(pixmap, mode, state)
    return icon
