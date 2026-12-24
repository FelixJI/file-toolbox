"""发票、工作簿合并和 PDF 排序共用的目录选择顺序。"""

import os
import stat
from collections.abc import Sequence
from pathlib import Path

from PySide6.QtWidgets import QLineEdit, QMessageBox, QPushButton, QWidget

from file_toolbox.common import settings


def _problem(value: str) -> str:
    if not value.strip():
        return "输出目录只有空白。请浏览选择文件夹，或清空输入框使用默认目录。"
    if "\0" in value:
        return "输出目录含无效字符，请浏览选择文件夹。"
    # 普通 Win32 路径会把这些结尾解释成相邻目录。保留显式的 . 和 .. 路径。
    path = Path(value)
    if (
        os.name == "nt"
        and not str(path).startswith("\\\\?\\")
        and any(part.endswith((" ", ".")) and part not in {".", ".."} for part in path.parts)
    ):
        return "目录名末尾有半角空格或句点，Windows 可能忽略它。请浏览选择正确的文件夹。"
    return ""


def _edge_spaces(path: Path) -> str:
    names = {"\u3000": "全角空格", "\u00a0": "不换行空格", " ": "半角空格"}
    spaces = dict.fromkeys(
        names.get(char, f"空白字符 U+{ord(char):04X}")
        for part in path.parts
        for char in (part[0], part[-1])
        if char.isspace()
    )
    return "、".join(spaces)


def show_directory_hint(edit: QLineEdit, button: QPushButton) -> None:
    """输入时标出难以看见的差别，不访问目录或读取偏好。"""

    def update(text: str) -> None:
        hint = ""
        if text:
            hint = "需改选" if _problem(text) else _edge_spaces(Path(text))
        button.setText(f"核对去向 · {hint}" if hint else "核对去向")

    edit.textChanged.connect(update)
    update(edit.text())


def _last_directory(key: str) -> Path | None:
    """上次路径明确失效才回退。卷、偏好或目录暂不可访问时，不能静默改变交付位置。"""
    saved = settings.get(key)
    if not isinstance(saved, str) or not saved:
        return None
    if _problem(saved):
        raise ValueError("上次目录含有无法确认的字符。请浏览选择本次的输出目录。")
    folder = Path(saved)
    if not folder.is_absolute():
        # 旧偏好只有相对路径，无法推断上次启动程序的位置。
        raise ValueError(f"上次只记录了相对目录“{saved}”。请浏览选择本次的输出目录。")
    try:
        info = folder.stat()
    except FileNotFoundError as exc:
        if getattr(exc, "winerror", None) not in (None, 2, 3):
            raise
        # 移走整个盘符也可能报“找不到路径”。确认根目录可用后才按已删除处理。
        Path(folder.anchor).stat()
        return None
    return folder if stat.S_ISDIR(info.st_mode) else None


def report_directory(
    parent: QWidget, text: str, key: str, files: Sequence[Path], *, review: bool = False
) -> Path | None:
    """查看与交付走同一判断。空输入才应用偏好，不裁剪路径，也不创建目录。"""
    if text:
        if problem := _problem(text):
            QMessageBox.warning(parent, "请核对输出目录", problem)
            return None
        folder = Path(text)
        via = "使用输出框指定的目录"
    else:
        try:
            previous = _last_directory(key)
        except ValueError as exc:
            QMessageBox.warning(parent, "请核对上次目录", str(exc))
            return None
        except OSError as exc:
            QMessageBox.warning(
                parent, "无法核对上次目录", f"请浏览选择本次的输出目录，或稍后重试。\n\n{exc}"
            )
            return None
        if previous is not None:
            folder = previous
            via = "沿用上次成功输出的目录"
        elif files:
            folder = files[0].parent
            via = "使用首个源文件所在目录"
        else:
            if review:
                QMessageBox.information(parent, "核对去向", "请先添加源文件，或浏览选择输出目录。")
            return Path(".")

    if review:
        absolute = folder.absolute()
        spaces = _edge_spaces(absolute)
        note = f"\n\n目录名首尾含{spaces}，将予以保留。" if spaces else ""
        QMessageBox.information(parent, "核对去向", f"{via}\n\n“{absolute}”{note}")
    return folder
