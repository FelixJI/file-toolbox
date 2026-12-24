"""Excel 合并核心:多个工作簿的工作表复制进一个新工作簿。

纯 openpyxl 实现,跨平台、不依赖 Office/WPS COM。openpyxl 在方法内延迟导入,
避免 CLI 入口与 GUI 启动链为 `--help`/首屏付出 openpyxl 导入成本(与 invoice
导出同策略)。复制内容:单元格值(或公式)、数字格式、字体/填充/边框/保护/对齐、
合并单元格、列宽与行高;图表、图片、透视表与宏(xlsm 的 VBA)不复制。

formulas 模式下,同一文件内的直接跨工作表引用改到合并后实际分配的工作表名
(见 formulas.py);无法安全重定向的源文件在复制任何工作表之前就失败并撤回名称。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from copy import copy, deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from file_toolbox.common.file_utils import check_batch_sources
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.loggable import LoggableMixin
from file_toolbox.common.operation_errors import OperationResultError, preserve_history_result
from file_toolbox.common.path_map import PathMap
from file_toolbox.core.excel_merge.constants import (
    MODE_FORMULAS,
    MODE_VALUES,
    SUPPORTED_SUFFIXES,
)
from file_toolbox.core.excel_merge.naming import SheetNamer, compose_sheet_base
from file_toolbox.core.excel_merge.types import (
    FailedSource,
    MergedSheet,
    MergeOptions,
    MergeResult,
    SheetPlan,
)
from file_toolbox.core.output_file import write_numbered_output

if TYPE_CHECKING:
    from openpyxl.workbook import Workbook
    from openpyxl.worksheet.worksheet import Worksheet

ProgressCallback = Callable[[int, int, str], None]
CancelCheck = Callable[[], bool]


def _source_labels(files: list[Path]) -> PathMap[str]:
    """跨目录同名时展示输入路径，用户可据此只补做失败的那一份。"""
    counts = Counter(path.name.casefold() for path in files)
    return PathMap(
        (path, str(path) if counts[path.name.casefold()] > 1 else path.name) for path in files
    )


class _SheetEntry(NamedTuple):
    """源工作簿中一个工作表的去向;ws 为 None 表示不进入输出的隐藏工作表。"""

    ws: Worksheet | None
    title: str
    target: str


class ExcelMergeService(LoggableMixin):
    """Excel 合并服务:plan_sheets 预览、merge 执行。"""

    def __init__(self, history_store: JsonHistoryStore | None = None) -> None:
        """初始化服务。

        Args:
            history_store: 历史存储;传入则 merge 成功写出输出后记录一条
                excel_merge 历史。None 表示不记录(默认)。
        """
        self._history_store = history_store

    # ==================== 预览 ====================

    def plan_sheets(
        self,
        files: list[Path],
        options: MergeOptions | None = None,
        progress_callback: ProgressCallback | None = None,
        *,
        unresolved: set[str] | None = None,
    ) -> tuple[list[SheetPlan], list[FailedSource]]:
        """读取每个源文件的工作表清单,给出合并后的目标名(不复制内容)。

        Args:
            files: 源文件列表。
            options: 合并选项(命名策略决定目标名);None 用默认(prefix/values)。
            progress_callback: (current, total, message) 进度回调。

        Returns:
            (计划行列表, 读取失败列表)。included=False 的行不会进入输出。
        """
        if options is None:
            options = MergeOptions()
        plans: list[SheetPlan] = []
        failed: list[FailedSource] = []
        namer = SheetNamer()
        labels = _source_labels(files)
        total = len(files)
        unavailable = check_batch_sources(files, None, unresolved) or {}
        for idx, path in enumerate(files, start=1):
            if progress_callback is not None:
                progress_callback(idx, total, f"读取 {labels[path]}")
            if issue := unavailable.get(str(path)):
                failed.append(FailedSource(labels[path], f"无法读取: {issue}"))
                continue
            next_namer = deepcopy(namer)
            source_plans: list[SheetPlan] = []
            stage = "无法读取"
            try:
                with self._closing_workbook(self._load_workbook(path, options.mode)) as src:
                    stage = "无法枚举工作表"
                    entries = self._plan_source(src, path, options, next_namer)
                    stage = "无法重定向公式"
                    rewrites = self._formula_rewrites(src, entries, options)
                    source_plans = [
                        SheetPlan(
                            labels[path],
                            entry.title,
                            entry.target,
                            entry.ws is not None,
                            self._plan_note(entry, rewrites),
                        )
                        for entry in entries
                    ]
            except MemoryError:
                raise
            except Exception as error:
                failed.append(FailedSource(labels[path], f"{stage}: {error}"))
                self.logger.warning("源文件预览失败,跳过: %s (%s)", path, error)
                continue
            plans.extend(source_plans)
            namer = next_namer
        return plans, failed

    # ==================== 执行 ====================

    def merge(
        self,
        files: list[Path],
        output: Path,
        options: MergeOptions | None = None,
        progress_callback: ProgressCallback | None = None,
        cancel_check: CancelCheck | None = None,
        *,
        unresolved: set[str] | None = None,
    ) -> MergeResult:
        """把 files 的工作表依次合并进一个新建工作簿并写出。

        Args:
            files: 源文件列表(按顺序合并)。
            output: 输出文件(后缀强制 .xlsx;已存在时自动加序号,绝不覆盖)。
            options: 合并选项;None 用默认(prefix/values/不含隐藏表)。
            progress_callback: (current, total, message) 进度回调(按源文件粒度)。
            cancel_check: 返回 True 时在下一个源文件前取消(不写输出)。

        Returns:
            MergeResult:success = 输出已写出(允许部分源文件失败)。
        """
        if options is None:
            options = MergeOptions()
        result: MergeResult | None = None
        try:
            with self._closing_workbook(self._new_workbook()) as dest:
                result = self._merge_into(
                    dest, files, output, options, progress_callback, cancel_check, unresolved
                )
        except Exception as error:
            if result is None:
                raise
            # 业务已返回,此时的异常来自输出工作簿收尾;保留真实产物/失败/取消状态。
            raise OperationResultError(result, f"输出工作簿关闭失败: {error}") from error
        with preserve_history_result(result):
            self._record_history(result, len(files), options)
        return result

    def _merge_into(
        self,
        dest: Workbook,
        files: list[Path],
        output: Path,
        options: MergeOptions,
        progress_callback: ProgressCallback | None,
        cancel_check: CancelCheck | None,
        unresolved: set[str] | None,
    ) -> MergeResult:
        """构建并提交输出;工作簿的关闭由调用方统一负责。"""
        namer = SheetNamer()
        merged: list[MergedSheet] = []
        failed: list[FailedSource] = []
        cancelled = False
        labels = _source_labels(files)
        total = len(files)
        unavailable = check_batch_sources(files, cancel_check, unresolved)
        for idx, path in enumerate(files, start=1):
            if unavailable is None or (cancel_check is not None and cancel_check()):
                cancelled = True
                self.logger.info("Excel 合并被取消,已处理 %d/%d 个文件", idx - 1, total)
                break
            if progress_callback is not None:
                progress_callback(idx, total, f"合并 {labels[path]}")
            if issue := unavailable.get(str(path)):
                failed.append(FailedSource(labels[path], f"无法读取: {issue}"))
                continue
            next_namer = deepcopy(namer)
            source_sheets: list[MergedSheet] = []
            previous_count = len(dest.worksheets)
            stage = "无法读取"
            try:
                with self._closing_workbook(self._load_workbook(path, options.mode)) as src:
                    stage = "无法枚举工作表"
                    entries = self._plan_source(src, path, options, next_namer)
                    # 先核对全部公式再复制:失败源不留下部分工作表,也不占用名称
                    stage = "无法重定向公式"
                    rewrites = self._formula_rewrites(src, entries, options)
                    stage = "无法复制工作表"
                    for entry in entries:
                        if entry.ws is None:
                            continue
                        dst = self._copy_worksheet(entry.ws, dest, entry.target)
                        self._apply_formula_rewrites(dst, rewrites.get(entry.title, {}))
                        source_sheets.append(MergedSheet(labels[path], entry.title, entry.target))
            except MemoryError:
                raise
            except Exception as error:
                self.logger.warning("源文件处理失败,撤回该源: %s (%s)", path, error)
                try:
                    for sheet in dest.worksheets[previous_count:]:
                        dest.remove(sheet)
                except Exception as cleanup_error:
                    self.logger.exception("撤回失败源工作表失败,终止合并: %s", path)
                    raise error from cleanup_error
                failed.append(FailedSource(labels[path], f"{stage}: {error}"))
                continue
            merged.extend(source_sheets)
            namer = next_namer

        if cancelled:
            return MergeResult(output=None, sheets=merged, failed=failed, cancelled=True)
        if not merged:
            reason = "没有可合并的工作表"
            if failed and len(failed) == total:
                reason = (
                    "全部源文件读取失败"
                    if all(item.error.startswith("无法读取:") for item in failed)
                    else "全部源文件处理失败"
                )
            return MergeResult(output=None, sheets=[], failed=failed, error_message=reason)

        output_path = self._normalize_output(output)
        try:
            output_path = write_numbered_output(output_path, dest.save)
        except Exception as e:
            self.logger.error("输出工作簿写出失败: %s (%s)", output_path, e)
            return MergeResult(
                output=None, sheets=merged, failed=failed, error_message=f"输出失败: {e}"
            )
        self.logger.info(
            "Excel 合并完成: %d 个文件 -> %d 个工作表 -> %s", total, len(merged), output_path
        )
        return MergeResult(output=output_path, sheets=merged, failed=failed)

    # ==================== 内部实现 ====================

    def _plan_source(
        self, src: Workbook, path: Path, options: MergeOptions, namer: SheetNamer
    ) -> list[_SheetEntry]:
        """按输出顺序登记源工作簿中每个工作表的去向并分配输出名;隐藏表默认排除。"""
        entries: list[_SheetEntry] = []
        for ws in src.worksheets:
            if ws.sheet_state != "visible" and not options.include_hidden:
                entries.append(_SheetEntry(None, ws.title, ""))
                continue
            target = namer.assign(compose_sheet_base(path.stem, ws.title, options.naming))
            entries.append(_SheetEntry(ws, ws.title, target))
        return entries

    @staticmethod
    def _plan_note(
        entry: _SheetEntry, rewrites: Mapping[str, Mapping[tuple[int, int], object]]
    ) -> str:
        """计划行的备注:被排除的隐藏表说明原因;有跨表公式要改写时说明数量。"""
        if entry.ws is None:
            return "隐藏工作表"
        changes = rewrites.get(entry.title)
        return f"重定向 {len(changes)} 处跨表公式" if changes else ""

    def _formula_rewrites(
        self, src: Workbook, entries: list[_SheetEntry], options: MergeOptions
    ) -> dict[str, dict[tuple[int, int], object]]:
        """formulas 模式:核对每个保留工作表的公式,返回 工作表 -> (坐标 -> 新值)。

        只读源工作表;values 模式不扫描。无法安全重定向的引用抛 FormulaRedirectError。
        """
        if options.mode != MODE_FORMULAS:
            return {}
        from file_toolbox.core.excel_merge.formulas import FormulaRedirector

        redirector = FormulaRedirector(
            {entry.title: entry.target for entry in entries if entry.ws is not None},
            [entry.title for entry in entries if entry.ws is None],
            tables=[
                name
                for ws in src.worksheets
                for table in ws.tables.values()
                for name in (table.name, table.displayName)
                if name
            ],
        )
        rewrites: dict[str, dict[tuple[int, int], object]] = {}
        workbook_names = frozenset(name.casefold() for name in src.defined_names)
        for entry in entries:
            if entry.ws is None:
                continue
            names = workbook_names.union(name.casefold() for name in entry.ws.defined_names)
            changes: dict[tuple[int, int], object] = {}
            for cell in entry.ws._cells.values():
                if cell.data_type != "f":
                    continue
                new_value = redirector.redirect_value(
                    cell.value, f"{entry.title}!{cell.coordinate}", names
                )
                if new_value != cell.value:
                    changes[(cell.row, cell.column)] = new_value
            if changes:
                rewrites[entry.title] = changes
        return rewrites

    @staticmethod
    def _apply_formula_rewrites(dst: Worksheet, changes: Mapping[tuple[int, int], object]) -> None:
        """把核对后的公式写回输出工作表(源工作表不动),并沿用公式类型。"""
        for (row, column), value in changes.items():
            cell = dst.cell(row=row, column=column)
            cell.value = value
            cell.data_type = "f"

    @contextmanager
    def _closing_workbook(self, workbook: Workbook) -> Iterator[Workbook]:
        """关闭本服务取得的工作簿;收尾异常不能取代已有主异常。"""
        try:
            yield workbook
        except BaseException as primary:
            try:
                workbook.close()
            except Exception as cleanup_error:
                self.logger.exception("Excel 工作簿关闭失败: %s", cleanup_error)
                primary.add_note(f"工作簿关闭也失败: {cleanup_error}")
            raise
        else:
            try:
                workbook.close()
            except Exception:
                self.logger.exception("Excel 工作簿关闭失败")
                raise

    def _load_workbook(self, path: Path, mode: str) -> Workbook:
        """打开源工作簿。后缀先于 openpyxl 校验,给清晰的中文错误。"""
        if path.suffix.lower() not in SUPPORTED_SUFFIXES:
            raise ValueError(
                f"不支持的格式 {path.suffix or '(无后缀)'},仅支持 {'/'.join(SUPPORTED_SUFFIXES)}"
            )
        try:
            from openpyxl import load_workbook
        except ImportError as e:  # pragma: no cover -- openpyxl 是 base 依赖,测试环境必装
            raise ImportError("Excel 合并需要 openpyxl 依赖,请重新安装 file-toolbox") from e
        return load_workbook(path, data_only=mode == MODE_VALUES)

    def _new_workbook(self) -> Workbook:
        """新建空输出工作簿(移除默认空工作表,避免占用 "Sheet" 名称)。"""
        from openpyxl import Workbook

        dest = Workbook()
        dest.remove(dest.active)
        return dest

    def _copy_worksheet(self, src_ws: Worksheet, dest: Workbook, title: str) -> Worksheet:
        """把源工作表的内容与样式复制为输出工作簿中的新工作表。"""
        dst = dest.create_sheet(title=title)
        # 与 openpyxl 自身的 WorksheetCopy 一样遍历已分配的格子；iter_rows 会补齐整个矩形。
        for cell in src_ws._cells.values():
            if cell.value is None and not cell.has_style:
                continue
            dst_cell = dst.cell(row=cell.row, column=cell.column, value=cell.value)
            if cell.value is not None:
                # 赋值会重新推断类型，公式形文本与 Excel 错误值需要沿用源表类型。
                dst_cell.data_type = cell.data_type
            if cell.has_style:
                # openpyxl 的样式对象属于源工作簿,需 copy 出独立副本再赋给目标
                dst_cell.font = copy(cell.font)
                dst_cell.border = copy(cell.border)
                dst_cell.fill = copy(cell.fill)
                dst_cell.number_format = cell.number_format
                dst_cell.protection = copy(cell.protection)
                dst_cell.alignment = copy(cell.alignment)
        for rng in src_ws.merged_cells.ranges:
            dst.merge_cells(str(rng))
        for letter, dim in src_ws.column_dimensions.items():
            if dim.width is not None:
                dst.column_dimensions[letter].width = dim.width
        for index, dim in src_ws.row_dimensions.items():
            if dim.height is not None:
                dst.row_dimensions[index].height = dim.height
        return dst

    def _normalize_output(self, output: Path) -> Path:
        """输出统一为 .xlsx(合并不保留 xlsm 宏)。"""
        if output.suffix.lower() != ".xlsx":
            return output.with_suffix(".xlsx")
        return output

    def _record_history(self, result: MergeResult, file_count: int, options: MergeOptions) -> None:
        """记录 excel_merge 历史(若注入了 history_store 且合并成功)。"""
        if self._history_store is None or not result.success:
            return
        assert result.output is not None  # success 蕴含 output 已写出
        self._history_store.add_record(
            "excel_merge",
            {
                "output": str(result.output),
                "file_count": file_count,
                "sheet_count": len(result.sheets),
                "failed_count": len(result.failed),
                "naming": options.naming,
                "mode": options.mode,
                "success": True,
            },
        )
