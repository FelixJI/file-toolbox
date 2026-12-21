"""Word 文档内容替换处理器(.doc/.docx),使用 pywin32 COM 接口。"""

from collections.abc import Callable, Iterable, Iterator, Mapping
from functools import partial
from os import stat_result
from pathlib import Path
from typing import Any, Protocol, Self

from file_toolbox.common.loggable import LoggableMixin
from file_toolbox.common.office_session import (
    ComSession,
    dispose_office_app,
    init_office_app,
    open_office_document,
)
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


class _Formatting(Protocol):
    def ClearFormatting(self) -> None: ...


class _Find(_Formatting, Protocol):
    Replacement: _Formatting

    def Execute(self, **options: object) -> bool: ...


class _WordRange(Protocol):
    Text: str
    Find: _Find
    Start: int
    End: int
    StoryType: int

    @property
    def Duplicate(self) -> Self: ...


class _TextFrame(Protocol):
    HasText: bool
    Previous: Self | None
    ContainingRange: _WordRange


class _Shape(Protocol):
    ID: int
    Type: int
    TextFrame: _TextFrame
    GroupItems: Iterable[Self]


def _shape_ranges(shapes: Iterable[_Shape], seen: set[int]) -> Iterator[_WordRange]:
    for shape in shapes:
        # Word 的页眉和页脚可能同时返回同一形状。链接文本框按整个文本流处理一次。
        key = shape.ID
        if key in seen:
            continue
        seen.add(key)
        if shape.Type == 6:  # msoGroup
            yield from _shape_ranges(shape.GroupItems, seen)
            continue
        frame = shape.TextFrame
        if frame.HasText and frame.Previous is None:
            yield frame.ContainingRange


def _word_ranges(doc: Any) -> Iterator[_WordRange]:
    """预览和执行共用的区域。正文文本框也出现在 StoryRanges(5)，统一从形状读取。"""
    yield doc.Content
    for story in doc.StoryRanges:
        if story.StoryType in (2, 3, 4):  # 脚注、尾注、批注
            yield story
    seen: set[int] = set()
    yield from _shape_ranges(doc.Shapes, seen)
    for index, section in enumerate(doc.Sections):
        for collection in (section.Headers, section.Footers):
            for part in collection:
                if not part.Exists or (index and part.LinkToPrevious):
                    continue
                yield part.Range
                yield from _shape_ranges(part.Shapes, seen)


class WordHandler(LoggableMixin):
    """Word 文档处理器"""

    def read_content(self, file_path: Path) -> str:
        """读取 Word 文档正文、附注、页眉页脚和文本框。"""
        word_app = None

        doc = None

        with ComSession():
            try:
                word_app = init_office_app("Word.Application")
                # Dispatch 成功即最强证据:登记进程内 kind 证据(预览读取链)
                record_office_session_success("word", "office")

                doc = open_office_document(word_app, "Documents", file_path, ReadOnly=True)

                return self._extract_all_text(doc)

            except Exception as e:
                self.logger.error(f"读取Word文档失败: {file_path} - {e}")

                raise

            finally:
                try:
                    if doc is not None:
                        doc.Close(False)
                finally:
                    doc = None
                    try:
                        dispose_office_app(word_app, "Word.Application", raise_on_error=True)
                    finally:
                        word_app = None

    def _extract_all_text(self, doc: Any) -> str:
        return "\n".join(text for area in _word_ranges(doc) if (text := area.Text))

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
            kind="word",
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

        doc = file.attach(open_office_document(app, "Documents", file.path, ReadOnly=True))
        full_text = self._extract_all_text(doc)
        file.close()
        del doc
        file.check()
        # Python 正则估算无法排除 Word 原生通配符命中。
        if not self._count_matches_in_text(full_text, operations) and not any(
            rule["type"] == ReplaceOperationType.REGEX_REPLACE.value for rule in operations
        ):
            return
        del full_text
        file.check()
        original = file.verify_source(need_stat=target is not None)
        doc = file.attach(open_office_document(app, "Documents", file.path))
        count = apply_office_rules(operations, partial(self._execute_operation, doc), file.check)
        if not count:
            return
        if target is None:
            file.save(count)
        else:
            assert original is not None
            upgrade_legacy_file(
                file.path,
                target,
                partial(doc.SaveAs2, FileFormat=16),
                file.close,
                file.check,
                original,
            )
            file.saved(count, target)

    def _execute_operation(self, doc: Any, operation: dict[str, Any]) -> int:
        """显式传递查找与替换参数，确保 Word 文本框也执行替换而非仅查找。"""
        params = operation.get("params", {})
        wildcards = operation.get("type") == ReplaceOperationType.REGEX_REPLACE.value
        target: str = params.get("pattern" if wildcards else "find", "")
        if not target:
            return 0
        sensitive = (
            not params.get("ignore_case", False)
            if wildcards
            else params.get("case_sensitive", False)
        )
        options = {
            "FindText": target,
            "MatchCase": sensitive,
            "MatchWholeWord": False,
            "MatchWildcards": wildcards,
            "MatchSoundsLike": False,
            "MatchAllWordForms": False,
            "Forward": True,
            "Wrap": 0,  # wdFindStop，不能越过当前区域
            "Format": False,
        }
        total = 0
        for area in _word_ranges(doc):
            # 普通文本用一次批量读取计数，通配符和 Word 特殊字符用原生查找。
            hits = (
                _native_match_count(area.Duplicate, options)
                if wildcards or "^" in target
                else count_text_matches(area.Text, [operation])
            )
            find = area.Find
            find.ClearFormatting()
            find.Replacement.ClearFormatting()
            if find.Execute(**options, ReplaceWith=params.get("replace", ""), Replace=2):
                total += max(1, hits)
        return total

    def _count_matches_in_text(self, content: str, operations: list[dict[str, Any]]) -> int:
        return count_text_matches(content, operations)


def _native_match_count(area: _WordRange, options: dict[str, object]) -> int:
    """只移动查找副本。无进展时中止，不能把异常当作零匹配后提交。"""
    end = area.End
    start = area.Start
    count = 0
    while start < end and area.Find.Execute(**options):
        next_start = area.End
        if next_start <= start:
            raise RuntimeError("Word 查找位置没有前进，请检查通配符")
        count += 1
        if next_start >= end:
            break
        start = next_start
        area.Start = start
        area.End = end
    return count
