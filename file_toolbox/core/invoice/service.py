"""InvoiceService:编排 解析 -> 去重 -> 导出。"""

import logging
import os
from collections.abc import Callable
from pathlib import Path

from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.operation_errors import (
    HistorySaveError,
    OperationResultError,
    preserve_history_result,
)
from file_toolbox.common.path_map import PathMap
from file_toolbox.core.invoice.dedupe import (
    DEDUPE,
    KEEP_ALL,
    MARK,
    dedupe_invoices,
)
from file_toolbox.core.invoice.parsers.base import UnsupportedFormatError, parse_invoice
from file_toolbox.core.invoice.types import FailedFile, Invoice, ParseResult

_logger = logging.getLogger(__name__)


def _require_distinct(excel: Path, report: Path) -> None:
    if excel.resolve() == report.resolve() or (
        excel.exists() and report.exists() and excel.samefile(report)
    ):
        raise ValueError(f"Excel 和 JSON 输出指向同一文件: {excel}, {report}")


def _with_format(path: Path, suffix: str) -> Path:
    if path.suffix.lower() == suffix:
        return path
    # GUI 和 CLI 均可将另一格式的默认文件名传入。只检查实际选择的格式。
    if path.suffix.lower() not in {".xlsx", ".json"} and path.is_dir():
        raise IsADirectoryError(f"请指定输出文件名，当前路径是文件夹：{path}")
    return path.with_suffix(suffix)


def _available(*paths: Path) -> tuple[Path, ...]:
    candidates = paths
    index = 0
    while any(os.path.lexists(p) for p in candidates):
        index += 1
        candidates = tuple(p.with_stem(f"{p.stem}_{index}") for p in paths)
    return candidates


def plan_exports(output_path: Path, fmt: str, json_path: Path | None = None) -> tuple[Path, ...]:
    """预览不占位。双格式共用序号，写入时仍必须排他提交。"""
    if fmt == "json":
        report = _with_format(json_path or output_path, ".json")
        return (report,) if report.is_dir() else _available(report)
    if fmt not in ("excel", "both"):
        raise ValueError(f"不支持的导出格式: {fmt}")
    excel = _with_format(output_path, ".xlsx")
    if fmt == "excel":
        return (excel,) if excel.is_dir() else _available(excel)

    # 既保留原始路径和硬链接的拒绝契约，也检查修正扩展名后的目标。
    if json_path is not None:
        _require_distinct(output_path, json_path)
    report = _with_format(json_path, ".json") if json_path else excel.with_suffix(".json")
    _require_distinct(excel, report)
    if excel.is_dir():
        return excel, report
    if report.is_dir():
        # 在第二步报错。重试时只为 Excel 避让已有文件，不能偷偷绕开指定的目录。
        return _available(excel)[0], report
    return _available(excel, report)


def _source_labels(files: list[Path]) -> PathMap[str]:
    """来源标签默认只取文件名;不同目录的同名文件用最少的尾部目录区分,不输出绝对路径。"""
    by_name: dict[str, list[Path]] = {}
    for fp in {str(f): Path(f) for f in files}.values():
        by_name.setdefault(fp.name, []).append(fp)
    labels = PathMap[str]()
    for paths in by_name.values():
        if len(paths) < 2:
            labels[paths[0]] = paths[0].name
            continue
        # 尾部完全相同才需要区分盘符或共享根。调换导入顺序不能改变来源标签。
        tails: dict[tuple[str, ...], list[Path]] = {}
        for path in paths:
            parts = path.parts[1:] if path.anchor else path.parts
            tails.setdefault(parts, []).append(path)
        depth = 1
        while depth < max(map(len, tails)) and len({tail[-depth:] for tail in tails}) < len(tails):
            depth += 1
        for tail, sources in tails.items():
            label = "/".join(tail[-depth:])
            for path in sources:
                if len(sources) == 1:
                    labels[path] = label
                else:
                    root = path.anchor.replace("\\", "/") or "相对路径"
                    labels[path] = f"[{root}] {label}"
    return labels


class InvoiceService:
    """发票识别编排服务:解析文件 -> 去重 -> 导出。"""

    def __init__(self, history_store: JsonHistoryStore | None = None) -> None:
        """初始化。

        Args:
            history_store: 历史存储;传入则在 export 成功后记录一条 invoice 历史
                (形状与原 GUI 内联写入一致)。None 表示不记录(默认)。
        """
        self._history_store = history_store

    def parse_files(
        self,
        files: list[Path],
        dedupe_strategy: str = KEEP_ALL,
        progress_callback: Callable[[int, int], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> ParseResult:
        """解析文件列表,应用去重,返回 ParseResult。

        单个文件解析失败进 failed,不中断整体。待核对(缺票号或同号字段冲突)的整组
        进入 pending:dedupe 下不混入 invoices 也不计入 duplicates,mark 下仍保留在 invoices。
        不同目录的同名文件以最少的尾部目录区分来源,不输出绝对路径。

        Args:
            files: 待解析文件列表。
            dedupe_strategy: 去重策略(KEEP_ALL/DEDUPE/MARK)。
            progress_callback: 可选进度回调 (current, total),每处理完一个文件后调用。
                None(默认)表示不回调,保持旧调用行为不变。
            cancel_check: 可选取消检查,返回 True 时在下一个文件前中断(已解析的保留,
                返回部分结果)。None(默认)表示不可取消,行为不变。
        """
        invoices: list[Invoice] = []
        failed: list[FailedFile] = []
        labels = _source_labels(files)
        total = len(files)
        for idx, fp in enumerate(files):
            if cancel_check is not None and cancel_check():
                break
            path = Path(fp)
            try:
                inv = parse_invoice(path, source_file=labels[path])
                invoices.append(inv)
            except UnsupportedFormatError as e:
                failed.append(FailedFile(file=labels[path], reason=str(e)))
            except Exception as e:  # noqa: BLE001 - 解析意外错误也记为失败
                _logger.exception("发票文件解析异常 file=%s", fp)
                failed.append(FailedFile(file=labels[path], reason=f"{type(e).__name__}: {e}"))
            if progress_callback is not None:
                progress_callback(idx + 1, total)

        kept, dups = dedupe_invoices(invoices, dedupe_strategy)
        pending = [inv for inv in kept if inv.review_reason]
        if dedupe_strategy != MARK:
            # dedupe 下待核对整组不混入可用汇总;mark 保留全部
            kept = [inv for inv in kept if not inv.review_reason]
        return ParseResult(invoices=kept, duplicates=dups, failed=failed, pending=pending)

    def export(
        self,
        result: ParseResult,
        output_path: Path,
        fmt: str = "excel",
        json_path: Path | None = None,
        dedupe_strategy: str = KEEP_ALL,
        file_count: int | None = None,
        invoice_count: int | None = None,
    ) -> list[Path]:
        """导出。fmt: excel | json | both。返回生成的文件列表。

        file_count/invoice_count 仅用于历史记录(默认 None → 记 0,保持旧调用兼容)。
        成功导出才记录历史(异常时不记录,与原 invoice_tab 行为一致)。
        """
        from file_toolbox.core.invoice.exporters.excel_exporter import export_excel
        from file_toolbox.core.invoice.exporters.json_exporter import export_json

        written: list[Path] = []
        target: Path | None = None
        try:
            if not result.invoices:
                raise ValueError("没有可导出的发票，请检查解析失败的文件")
            targets = plan_exports(output_path, fmt, json_path)
            if fmt in ("excel", "both"):
                target = targets[0]
                written.append(export_excel(result.invoices, target, pending=result.pending))
            if fmt in ("json", "both"):
                target = targets[-1]
                paired = (
                    fmt == "both"
                    and target == targets[0].with_suffix(".json")
                    and not target.is_dir()
                )
                if paired:
                    # Excel 提交时可能遭遇占名并重新编号，JSON 必须跟随实际路径。
                    target = written[0].with_suffix(target.suffix)
                written.append(
                    export_json(
                        result.invoices,
                        target,
                        dedupe_strategy,
                        result.failed,
                        paired=paired,
                        pending=result.pending,
                    )
                )
            if self._history_store is not None:
                with preserve_history_result(written):
                    self._history_store.add_record(
                        "invoice",
                        {
                            "file_count": file_count if file_count is not None else 0,
                            "invoice_count": invoice_count if invoice_count is not None else 0,
                            "dedupe_strategy": dedupe_strategy,
                            "fmt": fmt,
                            "outputs": [str(w) for w in written],
                        },
                    )
            return written
        except HistorySaveError:
            raise
        except KeyboardInterrupt as interrupt:
            if written:
                interrupt.add_note("中断前已导出：\n" + "\n".join(map(str, written)))
            raise
        except Exception as error:
            recovery = "\n\nExcel 已保留。修正路径后，可单独导出 JSON。" if written else ""
            location = f"{target}\n" if target is not None else ""
            raise OperationResultError(written, f"导出失败：{location}{error}{recovery}") from error

    @staticmethod
    def supported_dedupe_strategies() -> list[str]:
        return [KEEP_ALL, DEDUPE, MARK]

    @staticmethod
    def supported_formats() -> list[str]:
        """支持导出的格式。"""
        return ["excel", "json", "both"]
