"""重命名与内容替换共用的规则编辑。显式选择删除后使用空替换，取消不更改规则。"""

from __future__ import annotations

from typing import Protocol

from file_toolbox.core.batch_rename import MAX_NUMBER_DIGITS


class PromptCancelled(Exception):
    """用户取消本次编辑。"""


class Prompter(Protocol):
    def get_replacement(
        self, *, regex: bool, find: str, replacement: str | None, case_sensitive: bool
    ) -> tuple[str, str, bool]: ...

    def get_text(self, title: str, label: str, text: str = "") -> str: ...

    def get_int(
        self, title: str, label: str, value: int = 0, minimum: int = 0, maximum: int = 99
    ) -> int: ...

    def get_item(
        self, title: str, label: str, items: list[str], current: int = 0, editable: bool = False
    ) -> str: ...


_DELETE_MODES = {"开头的字符": "prefix", "末尾的字符": "suffix", "指定文本": "text"}


class OperationParamCollector:
    """只覆盖用户实际编辑的字段，保留模板中的位置、格式和大小写设置。"""

    def __init__(self, prompter: Prompter):
        self._p = prompter

    def collect(
        self, op_type: str, existing: dict[str, object] | None = None
    ) -> dict[str, object] | None:
        params = dict(existing or {})
        try:
            match op_type:
                case "add_prefix" | "add_suffix":
                    label = "前缀" if op_type == "add_prefix" else "后缀"
                    value = self._p.get_text(
                        f"添加{label}", f"{label}文本", str(params.get("text", ""))
                    )
                    if not value:
                        return None
                    params["text"] = value
                case "replace_text" | "simple_replace" | "regex_replace":
                    regex = op_type == "regex_replace"
                    key = "pattern" if regex else "find"
                    find, target, sensitive = self._p.get_replacement(
                        regex=regex,
                        find=str(params.get(key, "")),
                        replacement=str(params.get("replace", ""))
                        if existing is not None
                        else None,
                        case_sensitive=not params.get("ignore_case", False)
                        if regex
                        else bool(params.get("case_sensitive", False)),
                    )
                    if not find.strip():
                        return None
                    params[key] = find
                    params["replace"] = target
                    if regex:
                        params["ignore_case"] = not sensitive
                    elif sensitive or "case_sensitive" in params or op_type == "simple_replace":
                        params["case_sensitive"] = sensitive
                case "add_number":
                    params["start"] = self._p.get_int(
                        "添加序号",
                        "起始序号",
                        value=int(str(params.get("start", 1))),
                        minimum=-2_147_483_648,
                        maximum=2_147_483_647,
                    )
                    params["digits"] = self._p.get_int(
                        "添加序号",
                        "位数",
                        value=int(str(params.get("digits", 3))),
                        minimum=1,
                        maximum=MAX_NUMBER_DIGITS,
                    )
                case "delete_chars":
                    modes = list(_DELETE_MODES.values())
                    mode = str(params.get("delete_type", "prefix"))
                    choice = self._p.get_item(
                        "删除字符",
                        "删除范围",
                        list(_DELETE_MODES),
                        current=modes.index(mode) if mode in modes else 0,
                    )
                    mode = _DELETE_MODES[choice]
                    params["delete_type"] = mode
                    params["value"] = self._p.get_text(
                        "删除字符",
                        "要删除的文本" if mode == "text" else "要删除的字符数",
                        str(params.get("value", "")),
                    )
                case "add_date":
                    params["format"] = self._p.get_text(
                        "添加日期", "日期格式", str(params.get("format", "%Y%m%d"))
                    )
                case _:
                    return None
        except PromptCancelled:
            return None
        return params


def describe_replacement(params: dict[str, object], *, regex: bool) -> str:
    """明确区分删除和替换。正则、反斜杠与空格均按输入原样显示。"""
    source = params.get("pattern" if regex else "find", "")
    replacement = params.get("replace", "")
    kind = "正则替换" if regex else "文本替换"
    if regex and params.get("ignore_case"):
        kind += "（忽略大小写）"
    if not regex and params.get("case_sensitive"):
        kind += "（区分大小写）"
    target = f"「{replacement}」" if replacement else "删除匹配内容"
    return f"{kind}  「{source}」 → {target}"
