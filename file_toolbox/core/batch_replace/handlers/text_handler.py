"""
文本文件内容替换处理器

负责纯文本文件（.txt, .md）的读取和内容替换操作。
"""

import codecs
import re
import unicodedata
from collections.abc import Callable
from os import stat_result
from pathlib import Path
from typing import Any

from file_toolbox.common.file_utils import verify_file_version
from file_toolbox.core.batch_replace.staged_write import publish, staged_file
from file_toolbox.core.batch_replace.types import (
    ReplaceOperationType,
    count_text_matches,
    needs_case_folding,
)

# UTF-32 LE 的头两个字节与 UTF-16 LE 相同，优先识别长签名。
_SIGNATURES = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)


def _fixed_spelling(text: str, target: str, case_sensitive: bool) -> str | None:
    """全文只有一种 ASCII 大小写时只转换查找词，保持原文位置和非匹配部分。"""
    if not needs_case_folding(target, case_sensitive):
        return target
    if target.isascii() and text.isascii():
        if text.islower():
            return target.lower()
        if text.isupper():
            return target.upper()
    return None


class TextHandler:
    """文本文件处理器。预览和写入共用解码逻辑，不改动原有换行。"""

    def read_content(self, file_path: Path) -> str:
        content, _, _ = self._decode(file_path.read_bytes())
        return content

    @staticmethod
    def _decode(raw_data: bytes) -> tuple[str, str, bytes]:
        for signature, encoding in _SIGNATURES:
            if raw_data.startswith(signature):
                return raw_data[len(signature) :].decode(encoding), encoding, signature
        if b"\x00" in raw_data:
            raise ValueError(
                "检测到空字节，无法确定文本编码。请另存为 UTF-8 或带 BOM 的 Unicode 文本"
            )
        try:
            return raw_data.decode("utf-8"), "utf-8", b""
        except UnicodeDecodeError:
            pass

        try:
            # 按需导入:仅非 UTF-8 文本才需要 chardet;顶层导入会让内容替换页
            # 首切预付其冷导入成本(Issue #124)。
            import chardet

            detected = chardet.detect(raw_data)
            detected_encoding = detected.get("encoding")
            confidence = float(detected.get("confidence") or 0.0)
            if detected_encoding and confidence >= 0.5:
                return raw_data.decode(detected_encoding), detected_encoding, b""
        except (LookupError, TypeError, UnicodeError, ValueError):
            pass

        # 检测不可靠时保留常见中文/UTF-16 兼容路径；latin-1 作为无损最终兜底。
        for encoding in ("gb18030", "gbk", "utf-16-le"):
            try:
                return raw_data.decode(encoding), encoding, b""
            except UnicodeError:
                continue
        return raw_data.decode("latin-1"), "latin-1", b""

    @staticmethod
    def _encode(content: str, encoding: str) -> bytes:
        try:
            return content.encode(encoding)
        except UnicodeEncodeError as exc:
            raise ValueError(f"原编码 {encoding} 无法保存新内容，请先将文件转为 UTF-8") from exc

    def preview_file(
        self, path: Path, operations: list[dict[str, object]], link_count: int
    ) -> tuple[int, bool]:
        """返回顺序匹配总数和是否需要写入。只对确有变化的结果检查写入限制。"""
        original, encoding, _ = self._decode(path.read_bytes())
        count, changed = self._preview_text(original, operations, encoding)
        if changed:
            self._check_link_count(link_count)
        return count, changed

    def count_matches(self, content: str, operations: list[dict[str, object]]) -> int:
        """只按顺序统计匹配，不检查目标文件是否可写。"""
        return self._preview_text(content, operations, None)[0]

    def _preview_text(
        self, original: str, operations: list[dict[str, object]], encoding: str | None
    ) -> tuple[int, bool]:
        if not operations:
            return 0, False
        previous, count = self._apply_rules(original, operations[:-1])
        last = operations[-1]
        if encoding is None:
            return count + count_text_matches(previous, [last]), False
        params = last.get("params", {})
        replacement = params.get("replace") if isinstance(params, dict) else None
        # 最后一条插入原文没有的字面量时，只需计数即可判定结果不同。
        # 正则分组引用、可能抵消的规则和旧编码需要生成实际结果再判断。
        unicode_text = encoding in {"utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"}
        if (
            unicode_text
            and isinstance(replacement, str)
            and replacement
            and "\\" not in replacement
            and replacement not in original
        ):
            hits = count_text_matches(previous, [last])
            changed = hits > 0 or previous != original
        else:
            final, hits = self._apply_operation(previous, last)
            changed = final != original
            if changed and not unicode_text:
                self._encode(final, encoding)
        return count + hits, changed

    @staticmethod
    def _check_link_count(link_count: int) -> None:
        if link_count > 1:
            raise OSError("文件有多个硬链接，直接替换会断开链接，请先另存为独立文件")

    def replace_file(
        self,
        file_path: Path,
        operations: list[dict[str, object]],
        *,
        before_commit: Callable[[Path], bool] | None = None,
        preview_stat: stat_result | None = None,
    ) -> int | None:
        """仅提交实际变化。提交前由调用方完成备份及取消检查，取消返回 None。"""
        source = file_path.resolve(strict=True)
        expected = source.stat()
        verify_file_version(preview_stat, expected)
        original, encoding, signature = self._decode(source.read_bytes())
        content, count = self._apply_rules(original, operations)
        if content == original:
            return 0
        self._check_link_count(expected.st_nlink)
        data = signature + self._encode(content, encoding)
        with staged_file(source.parent, ".tmp") as staged:
            staged.write_bytes(data)
            # 备份固定到读取的原件。相对目录或符号链接在处理期间改指时不再提交。
            if before_commit is not None and not before_commit(source):
                return None
            verify_file_version(
                expected, file_path.stat(), "输入路径指向的文件已变化，请重新选择文件"
            )
            publish(source, staged, source, expected)
        return count

    def _apply_rules(self, content: str, operations: list[dict[str, Any]]) -> tuple[str, int]:
        total = 0
        for operation in operations:
            content, count = self._apply_operation(content, operation)
            total += count
        return content, total

    def _apply_operation(self, text: str, operation: dict[str, Any]) -> tuple[str, int]:
        """
        应用单个操作

        Args:
            text: 原始文本
            operation: 操作配置

        Returns:
            (新文本, 替换次数)
        """

        op_type = operation.get("type")
        params = operation.get("params", {})

        if op_type == ReplaceOperationType.SIMPLE_REPLACE.value:
            find_text = params.get("find", "")
            replace_text = params.get("replace", "")
            case_sensitive = params.get("case_sensitive", False)

            if not find_text:
                return text, 0

            spelling = _fixed_spelling(text, find_text, case_sensitive)
            if spelling is not None:
                hits = text.count(spelling)
                return (text.replace(spelling, replace_text) if hits else text), hits
            pattern = re.compile(re.escape(find_text), re.IGNORECASE)
            # 字面替换中的反斜杠不是反向引用；普通文本直接使用 subn 的快速路径。
            if "\\" in replace_text:
                return pattern.subn(lambda _m: replace_text, text)
            return pattern.subn(replace_text, text)

        elif op_type == ReplaceOperationType.REGEX_REPLACE.value:
            pattern_str = params.get("pattern", "")
            replace_text = params.get("replace", "")
            ignore_case = params.get("ignore_case", False)

            if not pattern_str:
                return text, 0

            try:
                flags = re.IGNORECASE if ignore_case else 0
                pattern = re.compile(pattern_str, flags)
                new_text, count = pattern.subn(replace_text, text)
                return new_text, count
            except re.error:
                return text, 0

        return text, 0

    @staticmethod
    def normalize_text(text: str) -> str:
        """
        标准化文本，移除不可见的 Unicode 字符

        Args:
            text: 原始文本

        Returns:
            标准化后的文本
        """
        if not text:
            return text

        # Unicode 标准化 (NFC 格式)
        text = unicodedata.normalize("NFC", text)

        # 移除零宽字符和其他不可见控制字符
        invisible_chars = [
            "\u200b",  # 零宽空格
            "\u200c",  # 零宽非连接符
            "\u200d",  # 零宽连接符
            "\u200e",  # 从左到右标记
            "\u200f",  # 从右到左标记
            "\ufeff",  # 零宽非断空格 (BOM)
            "\u00ad",  # 软连字符
            "\u2060",  # 词组连接符
        ]

        for char in invisible_chars:
            text = text.replace(char, "")

        return text
