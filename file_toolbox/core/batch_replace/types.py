"""
内容替换类型定义与参数校验规则
"""

import re
from collections.abc import MutableMapping
from enum import Enum
from os import stat_result
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from file_toolbox.common.op_schema import ParamRule

TEXT_FORMATS = frozenset({".txt", ".md"})
WORD_FORMATS = frozenset({".doc", ".docx"})
EXCEL_FORMATS = frozenset({".xls", ".xlsx"})
OFFICE_FORMATS = WORD_FORMATS | EXCEL_FORMATS
LEGACY_UPGRADES = {".doc": ".docx", ".xls": ".xlsx"}


class PreviewBlock(Enum):
    """已知改指且原件不可核实，不能像普通缺件那样重试。"""

    DIRECTORY_CHANGED = "选定后目录已变化，无法核对原件，请重新预览"


type PreviewVersion = stat_result | PreviewBlock | None


class ReplacePreview(TypedDict):
    """单文件预览。状态文字用于展示，调用方按 failed 判定成败。"""

    match_count: int
    status: str
    file_size: str
    needs_conversion: bool
    failed: bool
    estimated: bool
    unchanged: bool
    converted_path: NotRequired[Path]
    source_stat: NotRequired[stat_result | PreviewBlock]


class OfficeBatchResult(TypedDict):
    success_count: int
    total_replacements: int
    errors: list[str]
    upgraded: NotRequired[MutableMapping[Path, Path]]


class ReplaceOperationType(Enum):
    """替换操作类型枚举"""

    SIMPLE_REPLACE = "simple_replace"  # 简单文本替换
    REGEX_REPLACE = "regex_replace"  # 正则表达式替换


# 参数校验规则表(声明式,由 ContentReplaceService._validate_params 复用)。
REPLACE_PARAM_RULES: dict[str, ParamRule] = {
    ReplaceOperationType.SIMPLE_REPLACE.value: ParamRule(
        required=("find",),
        empty_messages={"find": "查找文本不能为空"},
        # find/replace 是文本值:op_parser._coerce 会把裸数字(如 replace=2026)转 int,
        # 文本替换语义要求字符串,否则 re.subn/text.replace 收到 int 报 TypeError。
        string_keys=("find", "replace"),
        bool_keys=("case_sensitive",),
    ),
    ReplaceOperationType.REGEX_REPLACE.value: ParamRule(
        required=("pattern",),
        empty_messages={"pattern": "正则表达式不能为空"},
        regex_key="pattern",
        string_keys=("pattern", "replace"),
        bool_keys=("ignore_case",),
    ),
}


def needs_case_folding(target: str, case_sensitive: bool) -> bool:
    """中文、数字和标点等没有大小写差异的字面量可直接按原文查找。"""
    return not case_sensitive and target.lower() != target.upper()


def count_text_matches(content: str | list[str], operations: list[dict[str, Any]]) -> int:
    """独立估算各条规则。Excel 的锚点、换行和匹配范围限于单个单元格。"""
    texts = (content,) if isinstance(content, str) else content
    total = 0
    for operation in operations:
        kind = operation.get("type")
        params = operation.get("params", {})
        if kind == ReplaceOperationType.SIMPLE_REPLACE.value:
            target = params.get("find", "")
            if not target:
                continue
            if not needs_case_folding(target, params.get("case_sensitive", False)):
                total += sum(text.count(target) for text in texts)
                continue
            # 保留 ASCII 快速路径，Unicode lower 可能产生额外码点。
            lowered = target.lower() if target.isascii() else None
            literal: re.Pattern[str] | None = None
            for text in texts:
                if lowered is not None and text.isascii():
                    total += text.lower().count(lowered)
                else:
                    if literal is None:
                        literal = re.compile(re.escape(target), re.IGNORECASE)
                    total += sum(1 for _ in literal.finditer(text))
        elif kind == ReplaceOperationType.REGEX_REPLACE.value:
            pattern = params.get("pattern", "")
            if not pattern:
                continue
            try:
                regex = re.compile(pattern, re.IGNORECASE if params.get("ignore_case") else 0)
            except re.error:
                # 历史规则可在校验前请求估算。实际执行前由服务报告语法错误。
                continue
            total += sum(1 for text in texts for _ in regex.finditer(text))
    return total
