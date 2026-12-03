"""Excel 文档内容替换处理器(.xls/.xlsx),使用 pywin32 COM 接口。"""

import contextlib
import re
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from file_toolbox.common.loggable import LoggableMixin
from file_toolbox.common.office_session import (
    ComSession,
    dispose_office_app,
    init_office_app,
    open_office_document,
)
from file_toolbox.core.batch_replace.handlers.biff_print_layout import (
    HeaderChanges,
    ordinary_sections,
)
from file_toolbox.core.batch_replace.handlers.legacy_print_save import save_with_print_layout
from file_toolbox.core.batch_replace.handlers.legacy_upgrade import (
    legacy_upgrade_target,
    upgrade_legacy_file,
)
from file_toolbox.core.office_capability import record_office_session_success

# 单个文件操作超时时间（秒）

FILE_OPERATION_TIMEOUT = 30


def _legacy_layout_may_match(sheet: Any, pattern: re.Pattern[str]) -> bool:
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
    legacy: bool,
    pending: HeaderChanges | None,
    pattern: re.Pattern[str],
    edit: Callable[[str], str],
) -> bool:
    if not legacy:
        return True
    if pending is None:
        return _legacy_layout_may_match(sheet, pattern)
    try:
        name = sheet.Name
    except Exception as error:
        raise _HeaderFooterWriteError("无法取得 BIFF8 工作表名称") from error
    # 后续操作也要看到前一条替换得到的页眉。
    if name in pending or _legacy_layout_may_match(sheet, pattern):
        pending.setdefault(name, []).append(edit)
    return False


def _write_header_footer_updates(page_setup: Any, updates: dict[str, str]) -> None:
    for field, text in updates.items():
        try:
            setattr(page_setup, field, text)
        except Exception as error:
            raise _HeaderFooterWriteError(f"写入 Excel 页眉页脚 {field} 失败: {error}") from error


class ExcelHandler(LoggableMixin):
    """Excel 文档处理器"""

    def read_content(self, file_path: Path) -> str:
        """

        读取 Excel 文档内容



        Args:

            file_path: 文件路径



        Returns:

            文档文本内容

        """

        excel_app = None

        wb = None

        with ComSession():
            try:
                excel_app = init_office_app("Excel.Application")
                # Dispatch 成功即最强证据:登记进程内 kind 证据(预览读取链)
                record_office_session_success("excel", "office")

                wb = open_office_document(excel_app, "Workbooks", file_path, ReadOnly=True)

                text_parts = []

                for sheet in wb.Worksheets:
                    used_range = sheet.UsedRange

                    if used_range is not None:
                        values = used_range.Value

                        if values is not None:
                            if isinstance(values, tuple):
                                for row in values:
                                    if isinstance(row, tuple):
                                        for cell_val in row:
                                            if cell_val is not None:
                                                text_parts.append(str(cell_val))

                                    elif row is not None:
                                        text_parts.append(str(row))

                            else:
                                text_parts.append(str(values))

                return "\n".join(text_parts)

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
    ) -> dict[str, Any]:  # pragma: no cover —— 入口边界(read_content 同款)已被
        # test_com_handlers 覆盖;但方法体含大量 Find/Replace 深链式 COM 遍历,
        # mock 测不可靠,真测需 Office。整体维持排除,避免虚增未覆盖行误导。
        """

        批量替换 Excel 文档



        Args:

            files: Excel 文件列表

            operations: 操作列表

            upgrade_format: 是否将 .xls 升级为 .xlsx

            cancel_check: 取消检查回调

            file_progress_callback: 文件进度回调



        Returns:

            {'success_count': int, 'total_replacements': int, 'errors': list}

        """

        session = ComSession()

        result: dict[str, Any] = {"success_count": 0, "total_replacements": 0, "errors": []}

        if not files or (cancel_check and cancel_check()):
            return result

        excel_app = None

        com_initialized = False

        try:
            try:
                session.__enter__()

                com_initialized = True

            except Exception as e:
                result["errors"].append(f"COM初始化失败: {e!s}")

                return result

            try:
                excel_app = init_office_app("Excel.Application")
                # Dispatch 成功即最强证据:登记进程内 kind 证据(替换执行链)
                record_office_session_success("excel", "office")

                # ScreenUpdating 是 batch_replace 的业务优化(批量替换时关闭屏幕刷新以
                # 提速),init_office_app 不设此项——故在此单独保留。
                excel_app.ScreenUpdating = False

            except Exception as e:
                result["errors"].append(f"无法启动Excel应用程序: {e!s}")

                return result

            for file_idx, file_path in enumerate(files):
                if file_progress_callback:
                    file_progress_callback(file_idx)

                if cancel_check and cancel_check():
                    break

                wb = None

                file_start_time = time.monotonic()
                file_replacements = 0

                try:

                    def check_timeout(start_time: float = file_start_time) -> None:
                        if cancel_check and cancel_check():
                            raise InterruptedError("已请求取消，当前 Office 调用返回后停止")
                        if time.monotonic() - start_time > FILE_OPERATION_TIMEOUT:
                            raise TimeoutError(
                                f"Office 调用返回后超过 {FILE_OPERATION_TIMEOUT}s 协作时限，停止后续操作"
                            )

                    upgrade_target = None
                    if upgrade_format and file_path.suffix.lower() == ".xls":
                        upgrade_target = legacy_upgrade_target(file_path, ".xlsx")

                    # 先读取内容检查匹配数

                    wb = open_office_document(excel_app, "Workbooks", file_path, ReadOnly=True)

                    check_timeout()

                    text_parts = []

                    for sheet in wb.Worksheets:
                        used_range = sheet.UsedRange

                        if used_range is not None:
                            values = used_range.Value

                            if values is not None:
                                if isinstance(values, tuple):
                                    for row in values:
                                        if isinstance(row, tuple):
                                            for cell_val in row:
                                                if cell_val is not None:
                                                    text_parts.append(str(cell_val))

                                        elif row is not None:
                                            text_parts.append(str(row))

                                else:
                                    text_parts.append(str(values))

                    legacy = file_path.suffix.lower() == ".xls"
                    native_biff8 = legacy and wb.FileFormat == 56
                    wb.Close(False)

                    wb = None

                    check_timeout()

                    content = "\n".join(text_parts)

                    match_count = self._count_matches_in_text(content, operations)

                    if match_count == 0:
                        continue

                    # 打开工作簿进行替换

                    # Excel 打开 BIFF8 时暂时改变 mtime，Close(False) 才恢复原值。
                    original = file_path.stat() if native_biff8 else None
                    wb = open_office_document(excel_app, "Workbooks", file_path)

                    check_timeout()

                    pending: HeaderChanges | None = {} if native_biff8 else None
                    for operation in operations:
                        try:
                            check_timeout()

                            count = self._execute_operation(
                                wb, operation, check_timeout, legacy, pending
                            )

                            file_replacements += count

                        except (TimeoutError, InterruptedError, _HeaderFooterWriteError):
                            raise

                        except Exception as op_error:
                            self.logger.error(f"Excel替换操作失败: {op_error}")

                            continue

                    check_timeout()

                    # 保存工作簿

                    if pending or upgrade_target is not None:

                        def close_document() -> None:
                            nonlocal wb
                            assert wb is not None
                            wb.Close(False)
                            wb = None

                        if pending:
                            assert original is not None
                            save_with_print_layout(
                                excel_app,
                                wb,
                                file_path,
                                upgrade_target,
                                pending,
                                close_document,
                                check_timeout,
                                original,
                            )
                        else:
                            assert upgrade_target is not None
                            upgrade_legacy_file(
                                file_path,
                                upgrade_target,
                                partial(wb.SaveAs, FileFormat=51),
                                close_document,
                                check_timeout,
                            )
                        result["success_count"] += 1
                        result["total_replacements"] += file_replacements

                    else:
                        wb.Save()
                        result["success_count"] += 1
                        result["total_replacements"] += file_replacements

                        wb.Close()

                        wb = None

                        check_timeout()

                except (TimeoutError, InterruptedError) as error:
                    result["errors"].append(f"{file_path.name}: {error}")
                    if wb is not None:
                        try:
                            wb.Close(False)
                        except Exception as cleanup_error:
                            result["errors"].append(f"关闭文档失败: {cleanup_error}")
                        wb = None
                    break

                except Exception as e:
                    result["errors"].append(f"{file_path.name}: {e!s}")

                    if wb is not None:
                        with contextlib.suppress(Exception):
                            wb.Close(False)
                        wb = None

        except Exception as e:
            result["errors"].append(f"Excel批量处理失败: {e!s}")

        finally:
            try:
                dispose_office_app(excel_app, "Excel.Application", raise_on_error=True)
            except Exception as cleanup_error:
                result["errors"].append(f"Excel清理失败: {cleanup_error}")
            excel_app = None
            if com_initialized:
                try:
                    session.__exit__(None, None, None)
                except Exception as cleanup_error:
                    result["errors"].append(f"COM释放失败: {cleanup_error}")

        return result

    def _execute_operation(
        self,
        wb: Any,
        operation: dict[str, Any],
        check_timeout: Callable[[], None] | None = None,
        legacy: bool = False,
        pending_headers: HeaderChanges | None = None,
    ) -> int:  # pragma: no cover
        """执行单个替换操作"""

        from file_toolbox.core.batch_replace.types import ReplaceOperationType

        op_type = operation.get("type")

        params: dict[str, Any] = operation.get("params", {})

        total_count = 0

        if op_type == ReplaceOperationType.SIMPLE_REPLACE.value:
            find_text = params.get("find", "")

            replace_text = params.get("replace", "")

            case_sensitive = params.get("case_sensitive", False)

            if not find_text:
                return 0

            # Excel 将 ~ 用作转义符，* 和 ? 用作通配符。仅 COM 的 What 参数需要转义。
            excel_pattern = find_text.replace("~", "~~").replace("*", "~*").replace("?", "~?")
            header_pattern = re.compile(
                re.escape(find_text), 0 if case_sensitive else re.IGNORECASE
            )
            for sheet in wb.Worksheets:
                if check_timeout:
                    check_timeout()

                count = self._count_excel_matches(sheet, excel_pattern, case_sensitive)

                total_count += count

                sheet.Cells.Replace(
                    What=excel_pattern,
                    Replacement=replace_text,
                    LookAt=2,
                    SearchOrder=1,
                    MatchCase=case_sensitive,
                    SearchFormat=False,
                    ReplaceFormat=False,
                )

                if _native_header_update_needed(
                    sheet,
                    legacy,
                    pending_headers,
                    header_pattern,
                    lambda value: header_pattern.sub(lambda _: replace_text, value),
                ):
                    self._replace_headers_footers(sheet, find_text, replace_text, case_sensitive)

        elif op_type == ReplaceOperationType.REGEX_REPLACE.value:
            pattern_str = params.get("pattern", "")

            replace_text = params.get("replace", "")

            ignore_case = params.get("ignore_case", False)

            if not pattern_str:
                return 0

            flags = re.IGNORECASE if ignore_case else 0

            try:
                pattern = re.compile(pattern_str, flags)

            except re.error:
                return 0

            for sheet in wb.Worksheets:
                if check_timeout:
                    check_timeout()

                used_range = sheet.UsedRange

                if used_range is None:
                    continue

                for row_idx in range(1, used_range.Rows.Count + 1):
                    if check_timeout:
                        check_timeout()

                    for col_idx in range(1, used_range.Columns.Count + 1):
                        cell = used_range.Cells(row_idx, col_idx)

                        if cell.Value is not None and isinstance(cell.Value, str):
                            new_val, count = pattern.subn(replace_text, cell.Value)

                            if count > 0:
                                cell.Value = new_val

                                total_count += count

                if _native_header_update_needed(
                    sheet, legacy, pending_headers, pattern, partial(pattern.sub, replace_text)
                ):
                    self._replace_headers_footers_regex(sheet, pattern, replace_text)

        return total_count

    def _count_matches_in_text(self, content: str, operations: list[dict[str, Any]]) -> int:
        """统计文本中的匹配数"""
        from file_toolbox.core.batch_replace.types import count_text_matches

        return count_text_matches(content, operations)

    def _count_excel_matches(
        self, sheet: Any, excel_pattern: str, match_case: bool
    ) -> int:  # pragma: no cover
        """统计 Excel 工作表中的匹配数"""
        count = 0
        used_range = sheet.UsedRange
        if used_range is None:
            return 0

        max_iterations = 100000  # 防止无限循环的安全限制
        iteration_count = 0

        first_found = None
        found = used_range.Find(
            What=excel_pattern,
            LookIn=-4163,  # xlValues
            LookAt=2,  # xlPart
            SearchOrder=1,  # xlByRows
            MatchCase=match_case,
        )

        while found is not None and iteration_count < max_iterations:
            if first_found is None:
                first_found = found.Address
            else:
                if found.Address == first_found:
                    break
            count += 1
            found = used_range.FindNext(found)
            if found is None:
                break
            iteration_count += 1

        if iteration_count >= max_iterations:
            self.logger.warning(
                f"Excel matching iteration limit reached ({max_iterations}). "
                f"Sheet may have corruption or circular references."
            )
        return count

    def _replace_headers_footers(
        self, sheet: Any, find_text: str, replace_text: str, case_sensitive: bool
    ) -> None:  # pragma: no cover
        """替换 Excel 页眉页脚"""

        updates: dict[str, str] = {}
        try:
            ps = sheet.PageSetup

            header_footer_props = [
                "LeftHeader",
                "CenterHeader",
                "RightHeader",
                "LeftFooter",
                "CenterFooter",
                "RightFooter",
            ]

            for prop in header_footer_props:
                try:
                    value = getattr(ps, prop)

                    if value:
                        if case_sensitive:
                            new_value = value.replace(find_text, replace_text)

                        else:
                            pattern = re.compile(re.escape(find_text), re.IGNORECASE)

                            new_value = pattern.sub(lambda _: replace_text, value)

                        if new_value != value:
                            updates[prop] = new_value

                except Exception:
                    pass

        except Exception as e:
            self.logger.error(f"Excel页眉页脚替换失败: {e}")
            return
        _write_header_footer_updates(ps, updates)

    def _replace_headers_footers_regex(
        self, sheet: Any, pattern: re.Pattern[str], replace_text: str
    ) -> None:  # pragma: no cover
        """使用正则替换 Excel 页眉页脚"""

        updates: dict[str, str] = {}
        try:
            ps = sheet.PageSetup

            header_footer_props = [
                "LeftHeader",
                "CenterHeader",
                "RightHeader",
                "LeftFooter",
                "CenterFooter",
                "RightFooter",
            ]

            for prop in header_footer_props:
                try:
                    value = getattr(ps, prop)

                    if value:
                        new_value, _ = pattern.subn(replace_text, value)

                        if new_value != value:
                            updates[prop] = new_value

                except Exception:
                    pass

        except Exception as e:
            self.logger.error(f"Excel页眉页脚正则替换失败: {e}")
            return
        _write_header_footer_updates(ps, updates)
