"""#193：发送已授权的关系分析请求，并在本地复核模型结果（与 Qt 无关）。

模型只解释确定性差异并提出候选关系。本地复核决定每条模型说明的状态：
``verified``（引用了方向正确、且本地高亮支持该方面的证据）、``model_only``（引用了证据但本地
规则无法核实，如责任主体）、``to_verify``（缺少证据或方向不符）。声称已生效、签章真实、
应当合并/删除等越界表述一律记入 ``out_of_scope`` 且结果不可采纳。任何模型结果都不会改变
``request.local_changes``。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Literal, cast

from file_toolbox.core.document_ai import (
    AnalysisPreview,
    Cancel,
    CredentialResolver,
    NotAuthorized,
    NotEnabled,
    ServiceConfig,
    Suggestions,
    environment_credential,
    prepare_preview,
    request_suggestions,
)

from .comparison import Comparison
from .relations import RelationRequest, build_relation_request, fit_budget
from .relations_schema import ASPECTS, ITEM_ID, RELATIONS, SIDES

ChangeStatus = Literal["verified", "model_only", "to_verify"]
_IDENTICAL = {"byte_identical", "normalized_text_identical"}
_VERIFIABLE = {"money", "duration", "ratio", "unit", "negation"}
# 模型不得下的结论：生效/效力、签章真实性、合并或删除处置（“对应合并”这类说明不算）。
_OUT_OF_SCOPE = re.compile(
    r"已生效|正式生效|现行有效|法律效力|具有效力|无效|作废|已失效|失效"
    r"|签章(?:真实|有效|属实|已核实|已验证|伪造)|印章(?:真实|有效|伪造)|签名(?:真实|有效|伪造)"
    r"|真实有效|已签章|已盖章|已签署"
    r"|自动(?:合并|删除|排除|丢弃)"
    r"|(?<!对)(?<![不无未])(?:建议|应|应当|予以|直接|可以|需要|务必|请)[^。；;\n]{0,6}(?:合并|删除|排除|丢弃)"
    r"|(?:文件|版本|合同|协议)(?:已)?(?:有效|无效|作废)"
)
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")


@dataclass(frozen=True)
class ModelChange:
    aspect: str
    before_evidence: str | None
    after_evidence: str | None
    note: str
    status: ChangeStatus
    reason: str
    fragment: int | None = None  # 对应的本地片段序号（按证据 ID），无则 None


@dataclass(frozen=True)
class RelationResult:
    request: RelationRequest
    relation: str
    confidence: str
    basis: str
    changes: tuple[ModelChange, ...]
    representative: str
    keep_together: tuple[str, ...]
    to_verify: tuple[str, ...]
    local_support: tuple[str, ...]
    conflicts: tuple[str, ...]
    out_of_scope: tuple[str, ...]
    notes: tuple[str, ...]
    cited: bool  # 关系依据必须覆盖明确选中的双方

    @property
    def adoptable(self) -> bool:
        """只有有本地支持、无冲突、无越界表述、非“无法判断”、引用了证据且没有待核实说明的建议才可采纳。"""
        return (
            self.relation != "undetermined"
            and bool(self.local_support)
            and not self.conflicts
            and not self.out_of_scope
            and self.confidence == "supported"
            and self.cited
            and not self.to_verify
            and self.unresolved == 0
        )

    @property
    def unresolved(self) -> int:
        """引用无效、方向错误或缺少证据而降为待核实的说明数。"""
        return sum(change.status == "to_verify" for change in self.changes)


def _formats(comparison: Comparison) -> tuple[str | None, str | None]:
    """两侧真实格式：优先片段的输入格式，否则用文件后缀；未知为 None。"""

    def pick(source: object, fallback: object) -> str | None:
        fmt = getattr(fallback, "format", None)
        if fmt:
            return str(fmt).lower().lstrip(".")
        name = str(getattr(source, "relative_path", "") or "")
        stem = name.replace("\\", "/").rsplit("/", 1)[-1]
        return stem.rsplit(".", 1)[-1].lower() if "." in stem else None

    first = comparison.fragments[:1]
    before_version = first[0].before_input if first else None
    after_version = first[0].after_input if first else None
    return pick(comparison.before, before_version), pick(comparison.after, after_version)


def _fragment(evidence: str | None) -> int | None:
    if evidence is None or not evidence[1:].isdigit():
        return None
    return int(evidence[1:])


def _consistency(request: RelationRequest, relation: str) -> tuple[list[str], list[str]]:
    """本地确定性事实与模型关系是否一致；不支持时留空，由人工判断。"""
    comparison = request.comparison
    kind = comparison.kind
    support: list[str] = []
    conflicts: list[str] = []
    if (
        relation in {"main_and_supplement", "same_template_independent"}
        and "missing_text" in comparison.issues
    ):
        conflicts.append("至少一侧无正文，证据不足")
    if relation == "same_version_different_format":
        before_format, after_format = _formats(comparison)
        if before_format is None or after_format is None:
            conflicts.append("无法核实两侧文件格式，不能认定同版不同格式")
        elif before_format == after_format:
            conflicts.append(f"两侧都是 .{before_format}，不是不同格式")
        elif kind in _IDENTICAL:
            support.append(
                f"本地比较：{kind}（两侧内容相同）；格式 .{before_format} → .{after_format}"
            )
        if kind == "near_revision":
            conflicts.append("本地发现修订差异，不是同版")
        if "different_projects" in comparison.issues:
            conflicts.append("本地标记为不同项目")
        if kind == "same_name_conflict":
            conflicts.append("本地标记为同名冲突")
        if "missing_text" in comparison.issues:
            conflicts.append("至少一侧无正文，无法比较内容")
    elif relation == "revision_replacement_candidate":
        if "different_projects" in comparison.issues:
            conflicts.append("项目不一致，差异不能证明修订替代关系")
        elif kind == "near_revision":
            support.append(f"本地比较：{kind}，{len(comparison.fragments)} 个差异片段")
        if kind in _IDENTICAL:
            conflicts.append("两侧文本相同，本地没有修订差异")
    elif relation == "main_and_supplement":
        if any("补充" in fact for fact in request.facts):
            support.append("调用方事实：存在补充协议线索")
    elif relation == "same_template_independent":
        if "different_projects" in comparison.issues or kind == "same_name_conflict":
            support.append("本地标记：不同项目或同名冲突")
        if kind in _IDENTICAL:
            conflicts.append("两侧内容相同，不是业务独立")
    return support, conflicts


def _change(raw: object, request: RelationRequest) -> ModelChange:
    entry = cast(Mapping[str, object], raw)
    aspect = str(entry["aspect"])
    before = cast("str | None", entry["before_evidence"])
    after = cast("str | None", entry["after_evidence"])
    note = str(entry["note"])
    sides, aspects = request.evidence_sides, request.evidence_aspects
    missing = [
        evidence for evidence in (before, after) if evidence is not None and evidence not in sides
    ]
    if aspect not in ASPECTS or missing:
        return ModelChange(
            aspect,
            before,
            after,
            note,
            "to_verify",
            f"引用了无效的证据 ID：{'、'.join(missing)}；该说明不可采纳",
            None,
        )
    wrong_side = [
        side
        for evidence, side in ((before, "A"), (after, "B"))
        if evidence is not None and sides.get(evidence) != side
    ]
    if wrong_side:
        label = "、".join(wrong_side)
        return ModelChange(
            aspect,
            before,
            after,
            note,
            "to_verify",
            f"证据方向不符（{label} 侧证据用错位置），不能采纳该说明",
            _fragment(before) or _fragment(after),
        )
    if before is None or after is None:
        return ModelChange(
            aspect,
            before,
            after,
            note,
            "to_verify",
            "未同时引用 A、B 两侧证据",
            _fragment(before) or _fragment(after),
        )
    index = _fragment(before)
    if not index or index != _fragment(after):
        return ModelChange(
            aspect,
            before,
            after,
            note,
            "to_verify",
            "变化须引用同一片段的 A、B 原文，不能混用概况或其他片段",
        )
    if aspect in _VERIFIABLE:
        found = set(aspects.get(before, ())) | set(aspects.get(after, ()))
        if aspect not in found:
            return ModelChange(
                aspect, before, after, note, "to_verify", "所引证据的本地差异不支持该方面", index
            )
        if not _note_matches(request, index, note):
            return ModelChange(
                aspect,
                before,
                after,
                note,
                "model_only",
                "证据可定位，但说明未引用两侧原文数值或与原文不一致，请对照原文核对",
                index,
            )
        return ModelChange(aspect, before, after, note, "verified", "本地差异与说明一致", index)
    return ModelChange(
        aspect, before, after, note, "model_only", "本地规则无法核实，请对照原文", index
    )


def _numbers(text: str) -> list[str]:
    return [value.replace(",", "") for value in _NUMBER_RE.findall(text)]


def _note_matches(request: RelationRequest, index: int | None, note: str) -> bool:
    """说明是否与所引证据一致：引用两侧数值且方向正确，不提证据里没有的数值。"""
    if not note.strip():
        return False
    if index is None or index > len(request.local_changes):
        return True  # 概况证据：无法本地核对
    change = request.local_changes[index - 1]
    before_numbers = _numbers(change.before.text)
    after_numbers = _numbers(change.after.text)
    if not before_numbers and not after_numbers:
        # 单看倍率或单位片段无法验证金额及方向。仅确认明确的否定词插入/删除。
        before, after = change.before.text.strip(), change.after.text.strip()
        if "negation" not in change.aspects or bool(before) == bool(after):
            return False
        action = "(?:增加|新增|插入)" if after else "(?:删除|移除)"
        return (
            re.fullmatch(
                rf"{action}否定词\s*{re.escape(after or before)}[。.]?", note.strip(), re.I
            )
            is not None
        )
    noted = _numbers(note)
    expected = before_numbers + after_numbers
    if any(value not in noted for value in expected):
        return False
    if any(value not in expected for value in noted):
        return False
    if before_numbers and after_numbers:
        first_before = min(noted.index(value) for value in before_numbers)
        first_after = min(noted.index(value) for value in after_numbers)
        if first_before > first_after:
            return False
    return True


def _out_of_scope(texts: Iterable[str]) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(match[0] for text in texts for match in _OUT_OF_SCOPE.finditer(text))
    )


def review(request: RelationRequest, suggestions: Suggestions) -> RelationResult:
    """把 #191 已校验的建议转为本地复核后的结果；不改任何本地差异。"""
    notes: list[str] = []
    entries = [item for item in suggestions.suggestions if item.item_id == ITEM_ID]
    if not entries:
        return RelationResult(
            request,
            "undetermined",
            "insufficient",
            "模型没有返回这对候选的建议",
            (),
            "none",
            (),
            (),
            (),
            (),
            (),
            ("模型未给出建议；请以本地差异为准",),
            False,
        )
    if len(entries) > 1:
        return RelationResult(
            request,
            "undetermined",
            "insufficient",
            f"模型对同一候选返回了 {len(entries)} 条建议，不取首项",
            (),
            "none",
            (),
            (),
            (),
            (),
            (),
            ("重复条目不采纳；请以本地差异为准",),
            False,
        )
    entry = entries[0]
    data = entry.data
    relation = str(data["relation"])
    confidence = str(data["confidence"])
    basis = str(data["basis"])
    changes = tuple(_change(raw, request) for raw in cast(list[object], data["changes"]))
    representative = str(data["representative"])
    keep = tuple(str(side) for side in cast(list[object], data["keep_together"]) if side in SIDES)
    verify = tuple(str(item) for item in cast(list[object], data["to_verify"]))
    if relation not in RELATIONS:
        notes.append("关系不在允许枚举内，按无法判断处理")
        relation = "undetermined"
    support, conflicts = _consistency(request, relation)
    cited = {request.evidence_sides.get(key) for key in entry.evidence_ids} == {"A", "B"}
    if not cited:
        verify = (*verify, "关系依据未同时引用 A、B 两侧的有效证据，需人工核对")
    if confidence == "weak":
        verify = (*verify, "模型自评证据较弱：关系与说明均需人工核对")
    if relation != "undetermined" and not support:
        verify = (*verify, "关系建议缺少本地确定性依据，需人工核对")
    verify = (*verify, *(f"与本地证据不一致：{item}" for item in conflicts))
    out_of_scope = _out_of_scope((basis, *verify, *(change.note for change in changes)))
    if out_of_scope:
        notes.append("模型给出越界表述（生效、签章或处置），该建议不可采纳")
    for change in changes:
        if change.status == "to_verify":
            verify = (*verify, f"[{change.aspect}] {change.reason}：{change.note}")
    explained = {
        change.fragment
        for change in changes
        if change.fragment is not None and change.status != "to_verify"
    }
    missed = [str(c.index) for c in request.local_changes if c.index not in explained]
    if missed:
        notes.append("模型未解释片段 " + "、".join(missed) + "；本地差异仍完整列出")
    return RelationResult(
        request,
        relation,
        confidence,
        basis,
        changes,
        representative,
        keep,
        verify,
        tuple(support),
        tuple(conflicts),
        out_of_scope,
        tuple(notes),
        cited,
    )


def analyze(
    config: ServiceConfig,
    request: RelationRequest,
    approved: AnalysisPreview,
    *,
    cancel: Cancel | None = None,
    credential_resolver: CredentialResolver = environment_credential,
) -> RelationResult:
    """发送一次已授权预览并本地复核；#191 的错误分类原样抛出，不改投、不重发。"""
    suggestions = request_suggestions(
        config, request.scope, approved, cancel=cancel, credential_resolver=credential_resolver
    )
    return review(request, suggestions)


def analyze_pair(
    config: ServiceConfig,
    comparison: Comparison,
    *,
    extra_facts: Iterable[str] = (),
    confirm: Callable[[AnalysisPreview, RelationRequest], bool],
    cancel: Cancel | None = None,
    credential_resolver: CredentialResolver = environment_credential,
) -> RelationResult:
    """供 #194 CLI 复用的无 Qt 入口：预览 → 显式确认 → 单次请求 → 本地复核。"""
    if not config.enabled:
        raise NotEnabled() from None
    request = fit_budget(config, build_relation_request(comparison, extra_facts=extra_facts))
    preview = prepare_preview(config, request.scope)
    if not confirm(preview, request):
        raise NotAuthorized() from None
    return analyze(config, request, preview, cancel=cancel, credential_resolver=credential_resolver)


__all__ = [
    "ChangeStatus",
    "ModelChange",
    "RelationResult",
    "analyze",
    "analyze_pair",
    "review",
]
