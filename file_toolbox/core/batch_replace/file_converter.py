"""文件格式转换服务:doc→docx、xls→xlsx,通过 Windows COM 调用 Office。

每个转换在调用线程内独立初始化 COM 并建立 Office 应用会话,用完即释放——专属
实例 Quit;ProgID 被 WPS 接管时按借用处理(不改全局属性、不 Quit、不接管已打开
的目标文档)。不复用 batch_pdf 的 EngineManager 缓存实例,因为后者为共享/缓存
设计,而 COM 应用绑定创建它的 STA 线程,跨线程复用会失效。
"""

import os
import stat
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from file_toolbox.common.office_session import (
    ComSession,
    dispose_office_app,
    init_office_app,
    open_office_document,
)
from file_toolbox.core.batch_replace.excel_workbook import open_batch_workbook
from file_toolbox.core.batch_replace.staged_write import publish
from file_toolbox.core.batch_replace.types import LEGACY_UPGRADES
from file_toolbox.core.office_capability import record_office_session_success
from file_toolbox.core.rename_execution import rename_no_replace

# 旧格式转换仅用 MS ProgID;Dispatch 成功后按 ProgID 登记对应 kind 的进程内证据
_LEGACY_KIND_BY_PROG_ID = {"Word.Application": "word", "Excel.Application": "excel"}


@dataclass(frozen=True)
class _LegacySpec:
    """旧格式→新格式转换的规格(差异点参数化,消除两份近乎复制的代码)。"""

    prog_id: str  # Office 应用 ProgID
    new_suffix: str  # 目标扩展名,如 ".docx"
    file_format: int  # SaveAs/SaveAs2 的 FileFormat 常量
    # open_doc(app, abs_path) -> document/workbook;app/doc 为 win32com 未类型化对象
    open_doc: Callable[[Any, str], Any]
    # save_doc(doc, abs_path, file_format) -> None
    save_doc: Callable[[Any, str, int], None]
    error_label: str  # 错误提示名


def _existing_output(source: Path, output: Path) -> os.stat_result | None:
    """只允许替换调用方明确指定且在转换期间未改变的普通文件。"""
    if source.resolve() == output.resolve():
        raise ValueError("转换的输出路径不能与源文件相同")
    try:
        info = output.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"输出位置不是普通文件: {output}")
    return info


def _save_conversion(source: Path, staged: Path, spec: _LegacySpec) -> None:
    """保留转换及清理错误。文档只关闭一次，释放引用后才退出当前线程的 COM 会话。"""
    errors: list[str] = []
    try:
        with ComSession():
            app = None
            doc = None
            try:
                app = init_office_app(spec.prog_id)
                record_office_session_success(_LEGACY_KIND_BY_PROG_ID[spec.prog_id], "office")
                doc = spec.open_doc(app, str(source.absolute()))
                spec.save_doc(doc, str(staged.absolute()), spec.file_format)
            except Exception as error:
                errors.append(str(error))
            finally:
                if doc is not None:
                    try:
                        doc.Close(False)
                    except Exception as error:
                        errors.append(f"关闭文档失败（{error}）")
                    doc = None
                try:
                    dispose_office_app(app, spec.prog_id, raise_on_error=True)
                except Exception as error:
                    errors.append(f"释放应用失败（{error}）")
                app = None
    except Exception as error:
        errors.append(f"COM 会话失败（{error}）")
    if errors:
        raise RuntimeError("。".join(errors))


class FileConverterService:
    """文件格式转换服务"""

    def __init__(self) -> None:
        self.temp_files: list[Path] = []  # 记录临时文件

    def is_conversion_needed(self, file_path: Path) -> bool:
        """
        判断文件是否需要转换

        Args:
            file_path: 文件路径

        Returns:
            是否需要转换（.doc 和 .xls 需要转换）
        """
        return file_path.suffix.lower() in LEGACY_UPGRADES

    def _convert_legacy_format(
        self, src_path: Path, spec: _LegacySpec, output_path: Path | None = None
    ) -> tuple[bool, Path, str]:
        """doc→docx / xls→xlsx 的通用实现,由两个公开方法复用。

        每次调用:本线程 CoInitialize → 建立 Office 应用会话 → 转换 → 关闭文档并
        释放会话 → CoUninitialize。
        """
        if sys.platform != "win32":
            return False, src_path, "此功能仅支持 Windows 系统"

        # 缺少 pywin32 时保留专用错误；不触碰目标文件。
        try:
            __import__("pythoncom")
        except ImportError:
            return False, src_path, "无法加载 pywin32，请检查 Windows 版应用或项目环境"

        try:
            expected = _existing_output(src_path, output_path) if output_path is not None else None
            # 默认预览只拥有独立临时文件，不占用或删除原文件旁的同名文档。
            # 显式输出在同目录暂存，COM/文档收尾成功后再原子晋升。
            fd, name = tempfile.mkstemp(
                prefix="file-toolbox-convert-",
                suffix=spec.new_suffix,
                dir=output_path.parent if output_path is not None else None,
            )
            os.close(fd)
            staged = Path(name)
            self.temp_files.append(staged)
            _save_conversion(src_path, staged, spec)
            if not staged.is_file() or staged.stat().st_size == 0:
                raise RuntimeError("Office 未生成有效的转换文件")
            if output_path is not None:
                try:
                    if expected is None:
                        rename_no_replace(staged, output_path)
                    else:
                        publish(output_path, staged, output_path, expected)
                except OSError as error:
                    raise OSError(f"无法写入转换结果 {output_path}（{error}）") from error
                self.temp_files.remove(staged)
                return True, output_path, ""
            return True, staged, ""
        except Exception as error:
            return False, src_path, f"{spec.error_label}转换失败: {error}"

    def convert_doc_to_docx(
        self, doc_path: Path, output_path: Path | None = None
    ) -> tuple[bool, Path, str]:
        """
        将 .doc 转换为 .docx

        Args:
            doc_path: doc文件路径
            output_path: 输出路径（可选，默认返回由本服务清理的独立临时 .docx 文件）

        Returns:
            (是否成功, 转换后的文件路径, 错误消息)
        """
        spec = _LegacySpec(
            prog_id="Word.Application",
            new_suffix=LEGACY_UPGRADES[".doc"],
            file_format=16,  # docx
            # 与 Excel 路径(open_batch_workbook)一致:借用的会话里目标文档已打开时不接管
            open_doc=lambda app, p: open_office_document(app, "Documents", Path(p)),
            save_doc=lambda doc, p, fmt: doc.SaveAs2(p, FileFormat=fmt),
            error_label="doc→docx",
        )
        return self._convert_legacy_format(doc_path, spec, output_path)

    def convert_xls_to_xlsx(
        self, xls_path: Path, output_path: Path | None = None
    ) -> tuple[bool, Path, str]:
        """
        将 .xls 转换为 .xlsx

        Args:
            xls_path: xls文件路径
            output_path: 输出路径（可选，默认返回由本服务清理的独立临时 .xlsx 文件）

        Returns:
            (是否成功, 转换后的文件路径, 错误消息)
        """
        spec = _LegacySpec(
            prog_id="Excel.Application",
            new_suffix=LEGACY_UPGRADES[".xls"],
            file_format=51,  # xlsx
            open_doc=lambda app, p: open_batch_workbook(app, Path(p), read_only=False),
            save_doc=lambda wb, p, fmt: wb.SaveAs(p, FileFormat=fmt),
            error_label="xls→xlsx",
        )
        return self._convert_legacy_format(xls_path, spec, output_path)

    def auto_convert_if_needed(self, file_path: Path) -> tuple[bool, Path, str]:
        """
        自动判断并转换文件（如果需要）

        Args:
            file_path: 文件路径

        Returns:
            (是否成功, 处理后的文件路径, 错误消息)
        """
        suffix = file_path.suffix.lower()

        if suffix == ".doc":
            return self.convert_doc_to_docx(file_path)
        elif suffix == ".xls":
            return self.convert_xls_to_xlsx(file_path)
        else:
            # 不需要转换
            return True, file_path, ""

    def cleanup_temp_files(self, *, strict: bool = False) -> None:
        """清理临时转换文件"""
        # 检查Python是否正在关闭
        import sys

        try:
            # 如果解释器正在关闭，跳过清理
            if not hasattr(sys, "modules") or not sys.modules.get("sys"):
                return
        except Exception:
            return

        errors: list[Exception] = []
        remaining: list[Path] = []
        for temp_file in self.temp_files:
            for attempt in range(2):
                try:
                    if temp_file.exists():
                        temp_file.unlink()
                    break
                except PermissionError as error:
                    if attempt == 0:
                        continue
                    errors.append(error)
                    remaining.append(temp_file)
                except Exception as error:
                    errors.append(error)
                    remaining.append(temp_file)
                    break
        # 保留未清理项供显式 close 重试,不能丢失失败证据。
        self.temp_files[:] = remaining
        if strict and errors:
            raise ExceptionGroup("临时文件释放失败: " + "; ".join(map(str, errors)), errors)

    def close(self, *, strict: bool = False) -> None:
        """关闭服务;CLI 的严格关闭会报告未能清理的临时文件。"""
        self.cleanup_temp_files(strict=strict)
