"""相对路径和文件名的正则命名规则，不读取文档正文。"""

import json
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal

from .models import FieldCandidate, NamedField, SourceRef, validate_native_parts, validate_root_id


@dataclass(frozen=True)
class NamingRule:
    rule_id: str
    target: Literal["relative_path", "filename"]
    pattern: re.Pattern[str]

    def __post_init__(self) -> None:
        validate_root_id(self.rule_id)
        if not self.pattern.groupindex:
            raise ValueError(f"规则 {self.rule_id} 至少需要一个命名捕获组")


@dataclass(frozen=True)
class NamingRules:
    rules: tuple[NamingRule, ...] = ()
    manual: Mapping[SourceRef, Mapping[str, str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if len({rule.rule_id for rule in self.rules}) != len(self.rules):
            raise ValueError("命名规则 id 不得重复")

    def extract(self, source: SourceRef) -> dict[str, NamedField]:
        candidates: dict[str, list[FieldCandidate]] = defaultdict(list)
        for name, value in self.manual.get(source, {}).items():
            candidates[name].append(FieldCandidate(value, "manual"))
        filename = PurePosixPath(source.relative_path).name
        for rule in self.rules:
            value_to_match = filename if rule.target == "filename" else source.relative_path
            if match := rule.pattern.search(value_to_match):
                for name, captured in match.groupdict().items():
                    if captured:
                        candidates[name].append(FieldCandidate(captured, f"rule:{rule.rule_id}"))
        return {
            name: NamedField(values[0], tuple(values), len({item.value for item in values}) > 1)
            for name, values in sorted(candidates.items())
        }


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("配置 JSON 不得包含重复的键")
        result[key] = value
    return result


def _object(value: object, allowed: set[str], label: str) -> dict[str, object]:
    if not isinstance(value, dict) or value.keys() - allowed:
        raise ValueError(f"{label} 须为对象且不含未知键")
    return value


def _array(value: object, label: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"{label} 须为数组")
    return value


def _string(data: dict[str, object], name: str) -> str:
    value = data.get(name)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} 须为非空字符串")
    return value


def load_rules(path: Path) -> NamingRules:
    """读取显式 UTF-8 JSON 配置（兼容 BOM）。无隐式配置查找。"""
    value: object = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_keys)
    config = _object(value, {"rules", "manual"}, "命名配置")
    rules = []
    for raw in _array(config.get("rules", []), "rules"):
        item = _object(raw, {"id", "target", "pattern"}, "规则")
        rule_id = _string(item, "id")
        target = _string(item, "target")
        if target != "relative_path" and target != "filename":
            raise ValueError("规则 target 须为 relative_path 或 filename")
        try:
            pattern = re.compile(_string(item, "pattern"))
        except (re.PatternError, OverflowError, RecursionError) as error:
            raise ValueError(f"命名规则正则无效: {error}") from error
        rules.append(
            NamingRule(rule_id, "filename" if target == "filename" else "relative_path", pattern)
        )

    manual: dict[SourceRef, dict[str, str]] = {}
    for raw in _array(config.get("manual", []), "manual"):
        item = _object(raw, {"root_id", "relative_path", "fields"}, "人工记录")
        root_id = _string(item, "root_id")
        relative = _string(item, "relative_path")
        if "\\" in relative or PureWindowsPath(relative).drive:
            raise ValueError("人工 relative_path 须为根内相对路径，请使用 / 分隔")
        source = SourceRef(root_id, relative)
        fields = item.get("fields")
        if source in manual or relative == ".":
            raise ValueError("人工记录须指向不同的文件来源")
        validate_native_parts(relative.split("/"))
        if not isinstance(fields, dict) or not fields:
            raise ValueError("人工 fields 须为非空对象")
        values: dict[str, str] = {}
        for name, field_value in fields.items():
            if not name.isidentifier() or not isinstance(field_value, str) or not field_value:
                raise ValueError("人工字段须使用标识符名称和非空字符串值")
            values[name] = field_value
        manual[source] = values
    return NamingRules(tuple(rules), manual)
