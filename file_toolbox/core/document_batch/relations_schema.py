"""#193 关系建议的输出结构、枚举与固定任务说明；满足 #191 的 json_schema strict 子集。

模型只解释一对显式选中的 A → B 候选，并提出可被人工采纳、改判或拒绝的候选关系；
结构中没有任何表示“已生效”“签章真实”“自动合并/删除”的字段。
"""

from __future__ import annotations

from typing import Literal

Relation = Literal[
    "same_version_different_format",
    "revision_replacement_candidate",
    "main_and_supplement",
    "same_template_independent",
    "undetermined",
]
Aspect = Literal["money", "duration", "ratio", "unit", "negation", "party", "other"]
Confidence = Literal["supported", "weak", "insufficient"]
Representative = Literal["A", "B", "none", "unsure"]

RELATIONS: tuple[str, ...] = (
    "same_version_different_format",
    "revision_replacement_candidate",
    "main_and_supplement",
    "same_template_independent",
    "undetermined",
)
ASPECTS: tuple[str, ...] = ("money", "duration", "ratio", "unit", "negation", "party", "other")
CONFIDENCE: tuple[str, ...] = ("supported", "weak", "insufficient")
REPRESENTATIVES: tuple[str, ...] = ("A", "B", "none", "unsure")

RELATION_LABELS = {
    "same_version_different_format": "同版不同格式",
    "revision_replacement_candidate": "修订替代候选",
    "main_and_supplement": "主件与补充",
    "same_template_independent": "模板相同但业务独立",
    "undetermined": "无法判断",
}
ASPECT_LABELS = {
    "money": "金额",
    "duration": "时限",
    "ratio": "比例",
    "unit": "单位",
    "negation": "否定词",
    "party": "责任主体",
    "other": "其他",
    "number": "数值（单位未知）",  # 仅本地类别
    "text": "文本",  # 仅本地类别
}
CONFIDENCE_LABELS = {"supported": "有证据支持", "weak": "证据较弱", "insufficient": "证据不足"}

ITEM_ID = "pair"
SIDES = ("A", "B")
# 证据 ID：``A0``/``B0`` 为两侧概况（确定性元数据），``A<n>``/``B<n>`` 为第 n 个片段的该侧原文。
OVERVIEW_EVIDENCE = {"A": "A0", "B": "B0"}

ITEM_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "relation": {"type": "string", "enum": list(RELATIONS)},
        "confidence": {"type": "string", "enum": list(CONFIDENCE)},
        "basis": {"type": "string"},
        "changes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "aspect": {"type": "string", "enum": list(ASPECTS)},
                    "before_evidence": {"type": ["string", "null"]},
                    "after_evidence": {"type": ["string", "null"]},
                    "note": {"type": "string"},
                },
                "required": ["aspect", "before_evidence", "after_evidence", "note"],
                "additionalProperties": False,
            },
        },
        "representative": {"type": "string", "enum": list(REPRESENTATIVES)},
        "keep_together": {"type": "array", "items": {"type": "string", "enum": list(SIDES)}},
        "to_verify": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "relation",
        "confidence",
        "basis",
        "changes",
        "representative",
        "keep_together",
        "to_verify",
    ],
    "additionalProperties": False,
}

TASK = (
    "根据 evidence 中按 A→B 方向给出的原文片段与概况，判断这一对候选的关系并逐项说明金额、时限、"
    "比例、单位、否定词和责任主体的变化。关系的 evidence_ids 必须同时引用 A 和 B。"
    "每条变化引用同一序号的原文（如 A1 和 B1），不能用概况 A0、B0 代替。before_evidence 只能引用 A 开头的证据 ID，"
    "after_evidence 只能引用 B 开头的证据 ID；没有对应证据时填 null 并把结论写入 to_verify。"
    "不得认定文件已生效、签章真实或应当合并、删除；无法判断时 relation 填 undetermined。"
)

__all__ = [
    "ASPECT_LABELS",
    "ASPECTS",
    "CONFIDENCE",
    "CONFIDENCE_LABELS",
    "ITEM_ID",
    "ITEM_SCHEMA",
    "OVERVIEW_EVIDENCE",
    "RELATION_LABELS",
    "RELATIONS",
    "REPRESENTATIVES",
    "SIDES",
    "TASK",
    "Aspect",
    "Confidence",
    "Relation",
    "Representative",
]
