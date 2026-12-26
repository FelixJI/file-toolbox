"""PDF 排序核心:按文字层提取每页排序键,重排页面写出新 PDF。

纯 pypdf 实现,跨平台、不依赖 Office/WPS COM。输入必须含文字层
(电子版或已 OCR 的扫描件);纯图像扫描页提取不到文字,会按未匹配策略处理。
输出只按新页序复制页面,不保留原文件的书签/目录;源文件永不修改,
输出已存在时自动加序号,绝不覆盖。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from os import fstat
from pathlib import Path
from typing import IO, TYPE_CHECKING

# 注意:pypdf(冷导入数十 ms)不在模块顶层导入——构造 PDF 排序页/worker 时
# 只需轻量组装;读写 PDF 的能力在 _plan_one/_write_sorted 首次调用时按需导入
# (Issue #124 首切响应预算)。
from file_toolbox.common.file_utils import check_batch_sources
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.loggable import LoggableMixin
from file_toolbox.common.operation_errors import preserve_history_result
from file_toolbox.core.output_file import write_numbered_output
from file_toolbox.core.pdf_sort.constants import (
    SORTED_MARKER,
    SUPPORTED_SUFFIXES,
)
from file_toolbox.core.pdf_sort.keys import compile_pattern, compute_order, extract_key
from file_toolbox.core.pdf_sort.types import (
    FailedFile,
    FilePlan,
    PagePlan,
    PdfFileVersion,
    SortedFile,
    SortOptions,
    SortResult,
)

if TYPE_CHECKING:
    from pypdf import PdfReader

ProgressCallback = Callable[[int, int, str], None]
CancelCheck = Callable[[], bool]


_SOURCE_CHANGED = "输入 PDF 已变更或无法访问，请重新预览后再排序"
_PLAN_CHANGED = "排序页序或匹配文字与预览不一致，请重新预览后再排序"


def _expected_version(
    versions: Mapping[Path, PdfFileVersion] | None, path: Path
) -> PdfFileVersion | None:
    if versions is None:
        return None
    if (expected := versions.get(path)) is None or PdfFileVersion.read(path) != expected:
        raise ValueError(_SOURCE_CHANGED)
    return expected


def _check_open_source(path: Path, stream: IO[bytes], expected: PdfFileVersion | None) -> None:
    if expected is not None and (
        not expected.matches_handle(fstat(stream.fileno())) or PdfFileVersion.read(path) != expected
    ):
        raise ValueError(_SOURCE_CHANGED)


class PdfSortService(LoggableMixin):
    """PDF 排序服务:plan_pages 预览、sort 执行。"""

    def __init__(self, history_store: JsonHistoryStore | None = None) -> None:
        """初始化服务。

        Args:
            history_store: 历史存储;传入则 sort 成功写出至少一个输出后记录一条
                pdf_sort 历史。None 表示不记录(默认)。
        """
        self._history_store = history_store

    # ==================== 预览 ====================

    def plan_pages(
        self,
        files: list[Path],
        options: SortOptions,
        progress_callback: ProgressCallback | None = None,
        *,
        expected_versions: Mapping[Path, PdfFileVersion] | None = None,
        unresolved: set[str] | None = None,
    ) -> tuple[list[FilePlan], list[FailedFile]]:
        """读取每个 PDF 的文字层,给出每页排序键与新页序(不写任何文件)。

        Args:
            files: 源 PDF 文件列表。
            options: 排序选项(pattern 非法时抛 ValueError)。
            progress_callback: (current, total, message) 进度回调。
            expected_versions: 如提供，只预览与快照版本相符的文件。

        Returns:
            (计划列表, 读取失败列表)。order 为 None 的计划不会进入输出。
        """
        regex = compile_pattern(options.pattern)
        plans: list[FilePlan] = []
        failed: list[FailedFile] = []
        total = len(files)
        unavailable = check_batch_sources(files, None, unresolved) or {}
        for idx, path in enumerate(files, start=1):
            if progress_callback is not None:
                progress_callback(idx, total, f"分析 {path.name}")
            if issue := unavailable.get(str(path)):
                failed.append(FailedFile(path.name, issue))
                continue
            try:
                expected = _expected_version(expected_versions, path)
                pages, order, note = self._plan_one(path, regex, options, expected)
            except ValueError as e:
                failed.append(FailedFile(path.name, str(e)))
                continue
            except Exception as e:
                failed.append(FailedFile(path.name, f"无法读取: {e}"))
                continue
            plans.append(FilePlan(file=path.name, pages=pages, order=order, note=note))
        return plans, failed

    # ==================== 执行 ====================

    def sort(
        self,
        files: list[Path],
        options: SortOptions,
        output: Path | None = None,
        progress_callback: ProgressCallback | None = None,
        cancel_check: CancelCheck | None = None,
        *,
        expected_versions: Mapping[Path, PdfFileVersion] | None = None,
        approved_plans: Mapping[Path, FilePlan] | None = None,
        unresolved: set[str] | None = None,
    ) -> SortResult:
        """按排序键重排每个 PDF 的页面并写出新文件。

        Args:
            files: 源 PDF 文件列表。
            options: 排序选项(pattern 非法时抛 ValueError)。
            output: 单文件时为输出文件路径(后缀强制 .pdf);
                多文件时为输出目录(在各自名称后加"排序"标记);None 写在源文件同目录。
            progress_callback: (current, total, message) 进度回调(按文件粒度)。
            cancel_check: 返回 True 时停止后续文件,保留已写出的输出。
            expected_versions: GUI 交接预览批准的版本；未提供时保持独立排序行为。
            approved_plans: GUI 批准的页序与匹配文字；受保护输入必须逐项一致。

        Returns:
            SortResult:取消保留部分结果但 success 为 False。
        """
        regex = compile_pattern(options.pattern)
        if (
            output is not None
            and len(files) > 1
            and output.suffix.lower() == ".pdf"
            and not output.is_dir()
        ):
            raise ValueError("多个文件时不支持指定单一输出文件,请指定输出目录或不使用 --output")
        sorted_files: list[SortedFile] = []
        failed: list[FailedFile] = []
        cancelled = False
        total = len(files)
        unavailable = check_batch_sources(files, cancel_check, unresolved)
        for idx, path in enumerate(files, start=1):
            if unavailable is None or (cancel_check is not None and cancel_check()):
                cancelled = True
                self.logger.info("PDF 排序被取消,已处理 %d/%d 个文件", idx - 1, total)
                break
            if progress_callback is not None:
                progress_callback(idx, total, f"排序 {path.name}")
            if issue := unavailable.get(str(path)):
                failed.append(FailedFile(path.name, issue))
                continue
            try:
                expected = _expected_version(expected_versions, path)
                approved = approved_plans.get(path) if approved_plans is not None else None
                pages, order, note = self._plan_one(path, regex, options, expected)
                if approved_plans is not None and approved != FilePlan(
                    path.name, pages, order, note
                ):
                    raise ValueError(_PLAN_CHANGED)
            except ValueError as e:
                failed.append(FailedFile(path.name, str(e)))
                self.logger.warning("源文件读取失败,跳过: %s (%s)", path, e)
                continue
            except Exception as e:
                failed.append(FailedFile(path.name, f"无法读取: {e}"))
                self.logger.warning("源文件读取失败,跳过: %s (%s)", path, e)
                continue
            if order is None:
                failed.append(FailedFile(path.name, note))
                continue
            if order == list(range(len(order))):
                sorted_files.append(SortedFile(path.name, None, pages, "顺序未变,未写出输出"))
                continue
            out_path = self._target_output(path, output, len(files))
            try:
                if approved is None:
                    out_path = self._write_sorted(path, order, out_path, expected)
                else:
                    out_path = self._write_sorted(
                        path, order, out_path, expected, verification=(regex, options, approved)
                    )
            except Exception as e:
                self.logger.error("输出 PDF 写出失败: %s (%s)", out_path, e)
                failed.append(FailedFile(path.name, f"写出失败: {e}"))
                continue
            sorted_files.append(SortedFile(path.name, out_path, pages))

        if not sorted_files and not cancelled:
            reason = "全部源文件失败" if failed else "没有可排序的 PDF"
            return SortResult(failed=failed, error_message=reason)

        self.logger.info(
            "PDF 排序完成: %d 个文件, 写出 %d 个输出",
            total,
            sum(1 for f in sorted_files if f.output is not None),
        )
        result = SortResult(sorted_files=sorted_files, failed=failed, cancelled=cancelled)
        with preserve_history_result(result):
            self._record_history(result, total, options)
        return result

    # ==================== 内部实现 ====================

    def _plan_one(
        self,
        path: Path,
        regex: re.Pattern[str],
        options: SortOptions,
        expected: PdfFileVersion | None = None,
    ) -> tuple[list[PagePlan], list[int] | None, str]:
        """读取一个 PDF,返回 (每页计划, 新页序或 None, 原因说明)。"""
        from pypdf import PdfReader  # 按需导入(见模块顶部说明)

        if path.suffix.lower() not in SUPPORTED_SUFFIXES:
            raise ValueError(
                f"不支持的格式 {path.suffix or '(无后缀)'},仅支持 {'/'.join(SUPPORTED_SUFFIXES)}"
            )
        with path.open("rb") as stream:
            _check_open_source(path, stream, expected)
            plan = self._plan_reader(PdfReader(stream), regex, options)
            _check_open_source(path, stream, expected)
            return plan

    @staticmethod
    def _plan_reader(
        reader: PdfReader, regex: re.Pattern[str], options: SortOptions
    ) -> tuple[list[PagePlan], list[int] | None, str]:
        if reader.is_encrypted:
            raise ValueError("加密 PDF 暂不支持,请先解除密码后重试")
        keys: list[str | None] = []
        for page in reader.pages:
            try:
                text = page.extract_text() or ""
            except Exception:
                text = ""  # 单页提取失败按未匹配处理,不拖垮整个文件
            keys.append(extract_key(text, regex))

        if not any(key is not None for key in keys):
            note = "没有任何页面匹配到排序文字(可能无文字层或格式不符)"
            pages = [PagePlan(p, "", False) for p, key in enumerate(keys)]
            return pages, None, note

        order = compute_order(keys, options.order, options.unmatched)
        if order is None:
            n = sum(1 for key in keys if key is None)
            note = f"{n} 页未匹配到排序文字(--unmatched fail,未排序)"
            pages = [PagePlan(p, key or "", key is not None) for p, key in enumerate(keys)]
            return pages, None, note

        position = {orig: pos for pos, orig in enumerate(order)}
        pages = [PagePlan(p, key or "", key is not None, position[p]) for p, key in enumerate(keys)]
        return pages, order, ""

    def _target_output(self, path: Path, output: Path | None, file_count: int) -> Path:
        """单文件:output 为输出文件(缺省 主名_排序.pdf);
        多文件:output 为输出目录(缺省源文件目录)。后缀统一 .pdf。"""
        if file_count == 1:
            target = (
                output if output is not None else path.parent / f"{path.stem}{SORTED_MARKER}.pdf"
            )
            if target.suffix.lower() != ".pdf":
                return target.with_suffix(".pdf")
            return target
        out_dir = output if output is not None else path.parent
        return out_dir / f"{path.stem}{SORTED_MARKER}.pdf"

    def _write_sorted(
        self,
        path: Path,
        order: list[int],
        output: Path,
        expected: PdfFileVersion | None = None,
        *,
        verification: tuple[re.Pattern[str], SortOptions, FilePlan] | None = None,
    ) -> Path:
        """按新页序把源 PDF 的页面复制进新文件(不保留原书签/目录)。"""
        from pypdf import PdfReader, PdfWriter  # 按需导入(见模块顶部说明)

        writer = PdfWriter()
        try:
            with path.open("rb") as stream:
                _check_open_source(path, stream, expected)
                reader = PdfReader(stream)
                if reader.is_encrypted:
                    raise ValueError("加密 PDF 暂不支持,请先解除密码后重试")
                if verification is not None:
                    # 用实际复制页面的 reader 再核对语义，不依赖时间戳识别原地改写。
                    regex, options, approved = verification
                    pages, actual_order, note = self._plan_reader(reader, regex, options)
                    if approved != FilePlan(path.name, pages, actual_order, note):
                        raise ValueError(_PLAN_CHANGED)
                writer.append(reader, pages=list(order), import_outline=False)
                if expected is not None:
                    # 暂存序列化前与完成后都复核；异常沿用既有暂存清理，不发布输出。
                    def write(temporary: IO[bytes]) -> None:
                        _check_open_source(path, stream, expected)
                        writer.write(temporary)
                        _check_open_source(path, stream, expected)

                    return write_numbered_output(output, write)
            return write_numbered_output(output, writer.write)
        finally:
            writer.close()

    def _record_history(self, result: SortResult, file_count: int, options: SortOptions) -> None:
        """记录 pdf_sort 历史(若注入了 history_store 且至少写出一个输出)。"""
        if self._history_store is None or result.written_count == 0:
            return
        self._history_store.add_record(
            "pdf_sort",
            {
                "file_count": file_count,
                "page_count": sum(len(f.pages) for f in result.sorted_files),
                "unmatched_count": sum(
                    1 for f in result.sorted_files for p in f.pages if not p.matched
                ),
                "order": options.order,
                "pattern": options.pattern,
                "outputs": [str(f.output) for f in result.sorted_files if f.output],
                "success": result.success,
                "cancelled": result.cancelled,
            },
        )
