"""Excel 文档内容替换处理器(.xls/.xlsx),使用 pywin32 COM 接口。"""

import re
from collections.abc import Callable, Iterator, Mapping
from functools import partial
from os import stat_result
from pathlib import Path
from typing import Any

from file_toolbox.common.loggable import LoggableMixin
from file_toolbox.common.office_session import (
    ComSession,
    dispose_office_app,
    init_office_app,
)
from file_toolbox.core.batch_replace.excel_workbook import open_batch_workbook
from file_toolbox.core.batch_replace.handlers.biff_print_layout import (
    HeaderChanges,
    ordinary_sections,
)
from file_toolbox.core.batch_replace.handlers.legacy_print_save import save_with_print_layout
from file_toolbox.core.batch_replace.handlers.legacy_upgrade import (
    legacy_upgrade_target,
    upgrade_legacy_file,
)
from file_toolbox.core.batch_replace.office_rules import (
    OfficeFile,
    apply_office_rules,
    run_office_batch,
)
from file_toolbox.core.batch_replace.types import (
    OfficeBatchResult,
    ReplaceOperationType,
    count_text_matches,
)
from file_toolbox.core.office_capability import record_office_session_success

# 单个文件操作超时时间（秒）

FILE_OPERATION_TIMEOUT = 30


def _layout_may_match(sheet: Any, pattern: re.Pattern[str]) -> bool:
    """只读查询当前表，确定普通六项均未命中时才跳过依赖打印机的 PageSetup。"""
    try:
        # GET.DOCUMENT 的 54/55 分别是普通页眉与页脚。显式引用也适用隐藏表。
        ref = f"[{sheet.Parent.Name}]{sheet.Name}".replace('"', '""')
        for item in (54, 55):
            layout = sheet.Application.ExecuteExcel4Macro(f'GET.DOCUMENT({item},"{ref}")')
            # 旧版 XLM 的错误值是整数；到达字符串长度边界时也不能证明未命中。
            if not isinstance(layout, str) or len(layout.encode("utf-16-le")) >= 255 * 2:
                return True
            if any(section and pattern.search(section) for section in ordinary_sections(layout)):
                return True
    except Exception:
        # 例如 Office 策略禁用了 XLM，继续用原有的逐字段替换路径。
        return True
    return False


class _HeaderFooterWriteError(RuntimeError):
    """已命中的页眉页脚未能写入，当前工作簿不能提交。"""


def _native_header_update_needed(
    sheet: Any,
    pending: HeaderChanges | None,
    pattern: re.Pattern[str],
    edit: Callable[[str], str],
) -> bool:
    if pending is None:
        return _layout_may_match(sheet, pattern)
    try:
        name = sheet.Name
    except Exception as error:
        raise _HeaderFooterWriteError("无法取得 BIFF8 工作表名称") from error
    # 后续操作也要看到前一条替换得到的页眉。
    if name in pending or _layout_may_match(sheet, pattern):
        pending.setdefault(name, []).append(edit)
    return False


def _write_header_footer_updates(page_setup: Any, updates: dict[str, str]) -> None:
    for field, text in updates.items():
        try:
            setattr(page_setup, field, text)
        except Exception as error:
            raise _HeaderFooterWriteError(f"写入 Excel 页眉页脚 {field} 失败: {error}") from error


def _value_rows(values: object) -> Iterator[tuple[object, ...]]:
    """Excel 对单个单元格返回标量，对连续区域返回行元组。"""
    for row in values if isinstance(values, tuple) else (values,):
        yield row if isinstance(row, tuple) else (row,)


def _workbook_cells(workbook: Any) -> list[str]:
    """只把单元格值带出读取阶段，在工作簿关闭前释放工作表和区域引用。"""
    parts: list[str] = []
    try:
        for sheet in workbook.Worksheets:
            used_range = sheet.UsedRange
            if used_range is None:
                continue
            for row in _value_rows(used_range.Value):
                parts.extend(str(value) for value in row if value is not None)
    finally:
        # 读取异常的 traceback 也可能在调用方关闭工作簿后继续存活。
        workbook = sheet = used_range = None
    return parts


class ExcelHandler(LoggableMixin):
    """Excel 文档处理器"""

    def read_content(self, file_path: Path) -> str:
        """返回供整篇阅读的纯文本。查找规则应使用保留单元格边界的 read_cells。"""
        return "\n".join(self.read_cells(file_path))

    def read_cells(self, file_path: Path) -> list[str]:
        """批量只读提取单元格，不把相邻值误认为同一段文字。"""
        excel_app = None

        wb = None

        with ComSession():
            try:
                excel_app = init_office_app("Excel.Application")
                # Dispatch 成功即最强证据:登记进程内 kind 证据(预览读取链)
                record_office_session_success("excel", "office")

                wb = open_batch_workbook(excel_app, file_path, read_only=True)

                return _workbook_cells(wb)

            except Exception as e:
                self.logger.error(f"读取Excel文档失败: {file_path} - {e}")

                raise

            finally:
                try:
                    if wb is not None:
                        wb.Close(False)
                finally:
                    wb = None
                    try:
                        dispose_office_app(excel_app, "Excel.Application", raise_on_error=True)
                    finally:
                        excel_app = None

    def batch_replace(
        self,
        files: list[Path],
        operations: list[dict[str, Any]],
        upgrade_format: bool = False,
        cancel_check: Callable[[], bool] | None = None,
        file_progress_callback: Callable[[int], None] | None = None,
        *,
        source_stats: Mapping[Path, stat_result] | None = None,
    ) -> OfficeBatchResult:
        """按文件执行全部规则，失败时放弃当前文件未保存的修改。"""
        return run_office_batch(
            files,
            kind="excel",
            start=init_office_app,
            process=partial(
                self._replace_file, operations=operations, upgrade_format=upgrade_format
            ),
            timeout=FILE_OPERATION_TIMEOUT,
            cancel_check=cancel_check,
            file_progress_callback=file_progress_callback,
            source_stats=source_stats,
        )

    def _replace_file(
        self,
        app: object,
        file: OfficeFile,
        *,
        operations: list[dict[str, Any]],
        upgrade_format: bool,
    ) -> None:
        target = legacy_upgrade_target(file.path) if upgrade_format else None

        wb = file.attach(open_batch_workbook(app, file.path, read_only=True))
        cells = _workbook_cells(wb)
        native_biff8 = file.path.suffix.lower() == ".xls" and wb.FileFormat == 56
        file.close()
        del wb
        file.check()
        # 普通页眉页脚只随正文处理，单元格都未命中时不进入写入会话。
        if not self._count_matches_in_text(cells, operations):
            return
        del cells
        file.check()
        # Excel 打开 BIFF8 时暂时改变 mtime，Close(False) 才恢复原值。
        original = file.verify_source(need_stat=native_biff8 or target is not None)
        wb = file.attach(open_batch_workbook(app, file.path, read_only=False))
        pending: HeaderChanges | None = {} if native_biff8 else None
        count = apply_office_rules(
            operations,
            partial(self._execute_operation, wb, check_timeout=file.check, pending_headers=pending),
            file.check,
        )
        # 公式重算也会更改 Saved。没有可写单元格命中时不能仅因打印字段而保存。
        if not count:
            return
        if pending:
            assert original is not None
            save_with_print_layout(
                app, wb, file.path, target, pending, file.close, file.check, original
            )
        elif target is not None:
            assert original is not None
            upgrade_legacy_file(
                file.path,
                target,
                partial(wb.SaveAs, FileFormat=51),
                file.close,
                file.check,
                original,
            )
        else:
            file.save(count)
            return
        file.saved(count, target)

    def _execute_operation(
        self,
        wb: Any,
        operation: dict[str, Any],
        check_timeout: Callable[[], None] | None = None,
        pending_headers: HeaderChanges | None = None,
    ) -> int:
        """无公式表的简单替换使用 Excel 原生查找。其他情况只写命中的文本常量。"""
        params = operation.get("params", {})
        literal = operation.get("type") == ReplaceOperationType.SIMPLE_REPLACE.value
        target: str = params.get("find" if literal else "pattern", "")
        replacement: str = params.get("replace", "")
        if not target:
            return 0
        sensitive = (
            params.get("case_sensitive", False) if literal else not params.get("ignore_case", False)
        )
        pattern = re.compile(
            re.escape(target) if literal else target, 0 if sensitive else re.IGNORECASE
        )
        # Excel 只对 What 使用 ~ 转义，Python 简单替换则必须按字面量写回反斜杠。
        what = target.replace("~", "~~").replace("*", "~*").replace("?", "~?") if literal else ""

        def edit(value: str) -> str:
            return (
                pattern.sub(lambda _: replacement, value)
                if literal
                else pattern.sub(replacement, value)
            )

        total = 0
        for sheet in wb.Worksheets:
            if check_timeout:
                check_timeout()
            area = sheet.UsedRange
            if area is not None:
                if literal and area.HasFormula is False and not replacement.startswith("="):
                    # FindNext 每次跨进程且只能统计单元格，无法区分同一单元格内的多处匹配。
                    count = 0
                    for row in _value_rows(area.Value):
                        if check_timeout:
                            check_timeout()
                        for value in row:
                            if value is not None:
                                count += sum(1 for _ in pattern.finditer(str(value)))
                    replaced = sheet.Cells.Replace(
                        What=what,
                        Replacement=replacement,
                        LookAt=2,
                        SearchOrder=1,
                        MatchCase=sensitive,
                        SearchFormat=False,
                        ReplaceFormat=False,
                    )
                    if replaced:
                        total += count
                else:
                    # 一次读取值，避免每个单元格多次跨进程访问。公式结果不能写回成常量。
                    for row_index, row in enumerate(_value_rows(area.Value), 1):
                        if check_timeout:
                            check_timeout()
                        for column, value in enumerate(row, 1):
                            if not isinstance(value, str):
                                continue
                            new, count = pattern.subn(
                                (lambda _: replacement) if literal else replacement, value
                            )
                            if not count or new == value:
                                continue
                            cell = area.Cells(row_index, column)
                            if cell.HasFormula is not False:
                                continue
                            cell.Value = "'" + new if new.startswith("=") else new
                            total += count
            if _native_header_update_needed(sheet, pending_headers, pattern, edit):
                self._replace_headers_footers(sheet, edit)
        return total

    def _count_matches_in_text(
        self, content: str | list[str], operations: list[dict[str, Any]]
    ) -> int:
        """统计文本中的匹配数"""
        return count_text_matches(content, operations)

    def _replace_headers_footers(self, sheet: Any, edit: Callable[[str], str]) -> None:
        """先收集普通页眉页脚的变化，再统一校验写入。"""
        updates: dict[str, str] = {}
        try:
            page_setup = sheet.PageSetup
        except Exception as error:
            raise RuntimeError(f"无法读取 Excel 页眉页脚，请检查默认打印机（{error}）") from error
        for prop in (
            "LeftHeader",
            "CenterHeader",
            "RightHeader",
            "LeftFooter",
            "CenterFooter",
            "RightFooter",
        ):
            try:
                value = getattr(page_setup, prop, "")
            except Exception as error:
                raise RuntimeError(
                    f"无法读取 Excel 页眉页脚 {prop}，请检查默认打印机（{error}）"
                ) from error
            if isinstance(value, str) and value:
                new = edit(value)
                if new != value:
                    updates[prop] = new
        _write_header_footer_updates(page_setup, updates)
