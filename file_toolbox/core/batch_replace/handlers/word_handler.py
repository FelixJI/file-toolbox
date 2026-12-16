"""Word 文档内容替换处理器(.doc/.docx),使用 pywin32 COM 接口。"""

import contextlib
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from file_toolbox.common.loggable import LoggableMixin
from file_toolbox.common.office_session import (
    ComSession,
    disable_screen_updating,
    dispose_office_app,
    init_office_app,
    open_office_document,
)
from file_toolbox.core.batch_replace.handlers.legacy_upgrade import (
    legacy_upgrade_target,
    upgrade_legacy_file,
)
from file_toolbox.core.office_capability import record_office_session_success

# 单个文件操作超时时间（秒）

FILE_OPERATION_TIMEOUT = 30


class WordHandler(LoggableMixin):
    """Word 文档处理器"""

    def read_content(self, file_path: Path) -> str:
        """

        读取 Word 文档内容（包含正文、页眉页脚、文本框）



        Args:

            file_path: 文件路径



        Returns:

            文档文本内容

        """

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

    def _extract_all_text(self, doc: Any) -> str:  # pragma: no cover
        """提取文档全文:正文 + 页眉页脚 + 文本框/形状。

        read_content 与 batch_replace 共用此逻辑,避免两处复制粘贴。
        """
        text_parts = []
        if doc.Content.Text:
            text_parts.append(doc.Content.Text)
        text_parts.extend(self._get_headers_footers_text(doc))
        text_parts.extend(self._get_shapes_text(doc))
        return "\n".join(text_parts)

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

        批量替换 Word 文档



        Args:

            files: Word 文件列表

            operations: 操作列表

            upgrade_format: 是否将 .doc 升级为 .docx

            cancel_check: 取消检查回调

            file_progress_callback: 文件进度回调



        Returns:

            {'success_count': int, 'total_replacements': int, 'errors': list}

        """

        session = ComSession()

        result: dict[str, Any] = {"success_count": 0, "total_replacements": 0, "errors": []}

        if not files or (cancel_check and cancel_check()):
            return result

        word_app = None

        com_initialized = False

        try:
            try:
                session.__enter__()

                com_initialized = True

            except Exception as e:
                result["errors"].append(f"COM初始化失败: {e!s}")

                return result

            try:
                word_app = init_office_app("Word.Application")
                # Dispatch 成功即最强证据:登记进程内 kind 证据(替换执行链)
                record_office_session_success("word", "office")

                # ScreenUpdating 是 batch_replace 的业务优化(批量替换时关闭屏幕刷新以
                # 提速),init_office_app 不设此项——故在此单独保留;只作用于专属应用。
                disable_screen_updating(word_app, "Word.Application")

            except Exception as e:
                result["errors"].append(f"无法启动Word应用程序: {e!s}")

                return result

            for file_idx, file_path in enumerate(files):
                if file_progress_callback:
                    file_progress_callback(file_idx)

                if cancel_check and cancel_check():
                    break

                doc = None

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
                    if upgrade_format and file_path.suffix.lower() == ".doc":
                        upgrade_target = legacy_upgrade_target(file_path, ".docx")

                    # 先读取内容检查匹配数

                    doc = open_office_document(word_app, "Documents", file_path, ReadOnly=True)

                    check_timeout()

                    full_text = self._extract_all_text(doc)

                    doc.Close(False)

                    doc = None

                    check_timeout()

                    match_count = self._count_matches_in_text(full_text, operations)

                    if match_count == 0:
                        continue

                    # 打开文档进行替换

                    doc = open_office_document(word_app, "Documents", file_path)

                    check_timeout()

                    for operation in operations:
                        try:
                            check_timeout()

                            count = self._execute_operation(doc, operation)

                            file_replacements += count

                        except (TimeoutError, InterruptedError):
                            raise

                        except Exception as op_error:
                            self.logger.error(f"Word替换操作失败: {op_error}")

                            continue

                    check_timeout()

                    # 保存文档

                    if upgrade_target is not None:

                        def close_document() -> None:
                            nonlocal doc
                            assert doc is not None
                            doc.Close(False)
                            doc = None

                        upgrade_legacy_file(
                            file_path,
                            upgrade_target,
                            partial(doc.SaveAs2, FileFormat=16),
                            close_document,
                            check_timeout,
                        )
                        result["success_count"] += 1
                        result["total_replacements"] += file_replacements

                    else:
                        doc.Save()
                        result["success_count"] += 1
                        result["total_replacements"] += file_replacements

                        doc.Close()

                        doc = None

                        check_timeout()

                except (TimeoutError, InterruptedError) as error:
                    result["errors"].append(f"{file_path.name}: {error}")
                    if doc is not None:
                        try:
                            doc.Close(False)
                        except Exception as cleanup_error:
                            result["errors"].append(f"关闭文档失败: {cleanup_error}")
                        doc = None
                    break

                except Exception as e:
                    result["errors"].append(f"{file_path.name}: {e!s}")

                    if doc is not None:
                        with contextlib.suppress(Exception):
                            doc.Close(False)
                        doc = None

        except Exception as e:
            result["errors"].append(f"Word批量处理失败: {e!s}")

        finally:
            try:
                dispose_office_app(word_app, "Word.Application", raise_on_error=True)
            except Exception as cleanup_error:
                result["errors"].append(f"Word清理失败: {cleanup_error}")
            word_app = None
            if com_initialized:
                try:
                    session.__exit__(None, None, None)
                except Exception as cleanup_error:
                    result["errors"].append(f"COM释放失败: {cleanup_error}")

        return result

    def _execute_operation(self, doc: Any, operation: dict[str, Any]) -> int:  # pragma: no cover
        """执行单个替换操作"""

        from file_toolbox.core.batch_replace.types import ReplaceOperationType

        op_type = operation.get("type")

        params: dict[str, Any] = operation.get("params", {})

        if op_type == ReplaceOperationType.SIMPLE_REPLACE.value:
            find_text = params.get("find", "")

            replace_text = params.get("replace", "")

            case_sensitive = params.get("case_sensitive", False)

            if not find_text:
                return 0

            count = self._count_word_matches(doc, find_text, case_sensitive, False)

            self._word_global_replace(doc, find_text, replace_text, case_sensitive, False)

            return count

        elif op_type == ReplaceOperationType.REGEX_REPLACE.value:
            pattern_str = params.get("pattern", "")

            replace_text = params.get("replace", "")

            ignore_case = params.get("ignore_case", False)

            if not pattern_str:
                return 0

            count = self._count_word_matches(doc, pattern_str, not ignore_case, True)

            self._word_global_replace(doc, pattern_str, replace_text, not ignore_case, True)

            return count

        return 0

    def _count_matches_in_text(self, content: str, operations: list[dict[str, Any]]) -> int:
        """统计文本中的匹配数"""
        from file_toolbox.core.batch_replace.types import count_text_matches

        return count_text_matches(content, operations)

    def _count_word_matches(
        self, doc: Any, find_text: str, match_case: bool, use_wildcards: bool
    ) -> int:  # pragma: no cover
        """统计 Word 文档中的匹配数"""
        count = 0
        max_iterations = 10000
        iteration_count = 0
        try:
            rng = doc.Content
            doc_end = rng.End
            rng.Start = 0
            last_start = -1
            while iteration_count < max_iterations:
                found = rng.Find.Execute(
                    FindText=find_text,
                    MatchCase=match_case,
                    MatchWholeWord=False,
                    MatchWildcards=use_wildcards,
                    Forward=True,
                    Wrap=0,
                )

                if not found:
                    break

                current_start = rng.Start
                if current_start == last_start:
                    break

                last_start = current_start
                count += 1
                iteration_count += 1

                new_start = rng.End
                if new_start >= doc_end:
                    break

                rng.Start = new_start
                rng.End = doc_end

                if rng.Start >= rng.End:
                    break
            if iteration_count >= max_iterations:
                self.logger.warning(
                    f"Word matching iteration limit reached ({max_iterations}). "
                    f"Document may have corruption or infinite loop."
                )
        except Exception as e:
            self.logger.error(f"统计Word匹配数时出错: {e}")
        return count

    def _word_global_replace(
        self,
        doc: Any,
        find_text: str,
        replace_text: str,
        match_case: bool,
        use_wildcards: bool,
    ) -> None:  # pragma: no cover
        """Word 全局替换：遍历所有 StoryRanges"""
        story_types = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]
        max_story_iterations = 1000  # 防止无限循环的安全限制
        for story_type in story_types:
            try:
                story_range = doc.StoryRanges(story_type)
                iteration_count = 0
                while story_range is not None and iteration_count < max_story_iterations:
                    try:
                        story_range.Find.ClearFormatting()
                        story_range.Find.Replacement.ClearFormatting()
                        story_range.Find.Execute(
                            FindText=find_text,
                            MatchCase=match_case,
                            MatchWholeWord=False,
                            MatchWildcards=use_wildcards,
                            MatchSoundsLike=False,
                            MatchAllWordForms=False,
                            Forward=True,
                            Wrap=1,
                            Format=False,
                            ReplaceWith=replace_text,
                            Replace=2,
                        )

                        story_range = story_range.NextStoryRange
                        iteration_count += 1
                    except Exception:
                        break
                if iteration_count >= max_story_iterations:
                    self.logger.warning(
                        f"StoryRange iteration limit reached for story type {story_type}. "
                        f"Possible circular reference or document corruption."
                    )
            except Exception:
                pass

        # 额外处理形状中的文本

        self._replace_shapes(doc, find_text, replace_text, match_case, use_wildcards)

    def _get_headers_footers_text(self, doc: Any) -> list[str]:  # pragma: no cover
        """获取页眉页脚文本"""

        text_parts = []

        try:
            for section in doc.Sections:
                for header_type in [1, 2, 3]:
                    try:
                        header = section.Headers(header_type)

                        if header.Exists and header.Range.Text:
                            text_parts.append(header.Range.Text)

                    except Exception:
                        pass

                for footer_type in [1, 2, 3]:
                    try:
                        footer = section.Footers(footer_type)

                        if footer.Exists and footer.Range.Text:
                            text_parts.append(footer.Range.Text)

                    except Exception:
                        pass

        except Exception as e:
            self.logger.error(f"获取页眉页脚文本失败: {e}")

        return text_parts

    def _get_shapes_text(self, doc: Any) -> list[str]:  # pragma: no cover
        """获取形状（文本框）中的文本"""

        text_parts = []

        try:
            text_parts.extend(self._get_shapes_text_from_collection(doc.Shapes))

            for section in doc.Sections:
                for header_type in [1, 2, 3]:
                    try:
                        header = section.Headers(header_type)

                        if header.Exists:
                            text_parts.extend(self._get_shapes_text_from_collection(header.Shapes))

                    except Exception:
                        pass

                for footer_type in [1, 2, 3]:
                    try:
                        footer = section.Footers(footer_type)

                        if footer.Exists:
                            text_parts.extend(self._get_shapes_text_from_collection(footer.Shapes))

                    except Exception:
                        pass

        except Exception as e:
            self.logger.error(f"获取形状文本失败: {e}")

        return text_parts

    def _get_shapes_text_from_collection(self, shapes: Any) -> list[str]:  # pragma: no cover
        """从 Shapes 集合提取文本"""

        text_parts = []

        try:
            for shape in shapes:
                try:
                    if shape.TextFrame.HasText:
                        text = shape.TextFrame.TextRange.Text

                        if text:
                            text_parts.append(text)

                except Exception:
                    pass

                try:
                    if shape.Type == 6:  # msoGroup
                        text_parts.extend(self._get_shapes_text_from_collection(shape.GroupItems))

                except Exception:
                    pass

        except Exception:
            pass

        return text_parts

    def _replace_shapes(
        self,
        doc: Any,
        find_text: str,
        replace_text: str,
        match_case: bool,
        use_wildcards: bool,
    ) -> None:  # pragma: no cover
        """替换形状中的文本"""

        try:
            self._replace_shapes_in_collection(
                doc.Shapes, find_text, replace_text, match_case, use_wildcards
            )

            for section in doc.Sections:
                for header_type in [1, 2, 3]:
                    try:
                        header = section.Headers(header_type)

                        if header.Exists:
                            self._replace_shapes_in_collection(
                                header.Shapes,
                                find_text,
                                replace_text,
                                match_case,
                                use_wildcards,
                            )

                    except Exception:
                        pass

                for footer_type in [1, 2, 3]:
                    try:
                        footer = section.Footers(footer_type)

                        if footer.Exists:
                            self._replace_shapes_in_collection(
                                footer.Shapes,
                                find_text,
                                replace_text,
                                match_case,
                                use_wildcards,
                            )

                    except Exception:
                        pass

        except Exception as e:
            self.logger.error(f"替换形状失败: {e}")

    def _replace_shapes_in_collection(
        self,
        shapes: Any,
        find_text: str,
        replace_text: str,
        match_case: bool,
        use_wildcards: bool,
    ) -> None:  # pragma: no cover
        """在 Shapes 集合中执行替换"""

        try:
            for shape in shapes:
                try:
                    if shape.TextFrame.HasText:
                        rng = shape.TextFrame.TextRange

                        find = rng.Find

                        find.ClearFormatting()

                        find.Replacement.ClearFormatting()

                        find.Text = find_text

                        find.Replacement.Text = replace_text

                        find.Forward = True

                        find.Wrap = 1

                        find.Format = False

                        find.MatchCase = match_case

                        find.MatchWholeWord = False

                        find.MatchWildcards = use_wildcards

                        find.MatchSoundsLike = False

                        find.MatchAllWordForms = False

                        find.Execute(Replace=2)

                except Exception:
                    pass

                try:
                    if shape.Type == 6:  # msoGroup
                        self._replace_shapes_in_collection(
                            shape.GroupItems,
                            find_text,
                            replace_text,
                            match_case,
                            use_wildcards,
                        )

                except Exception:
                    pass

        except Exception as e:
            self.logger.error(f"替换形状集合失败: {e}")
