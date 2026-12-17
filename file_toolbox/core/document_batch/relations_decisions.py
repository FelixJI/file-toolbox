"""#193 关系决定（纯逻辑）：只针对用户显式选中的 A、B 两项记录候选关系、拆组或保留全部。

- 不读写文件、不改扫描结果；输入的 ReviewDecisions 不被修改，操作返回新的决定。
- 绝不自动改变其他成员、人工复核或检索代表；代表只沿用界面已人工指定者，缺失时不自动指定。
- 若操作会让原组其余成员失去已指定的检索代表（导出可能变化），计划要求显式确认，
  否则抛出 ConfirmationRequired；禁止静默丢失。
- 关系记录随人工决定一起保存（``ReviewDecisions.relations``），GUI 与离线 CLI 共用同一解析。
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from typing import Literal

from file_toolbox.core.document_batch.decisions import DecisionGroup, GroupState, ReviewDecisions
from file_toolbox.core.document_batch.models import SourceRef
from file_toolbox.core.document_batch.relations_result import RelationResult
from file_toolbox.core.document_batch.relations_schema import (
    CONFIDENCE,
    CONFIDENCE_LABELS,
    RELATIONS,
)

_MAX_BASIS_CHARS = 2000
ActionKind = Literal["record_relation", "split", "keep_all"]
_KEYS = frozenset({"before", "after", "relation", "source", "confidence", "basis"})
_SOURCE_KEYS = frozenset({"root_id", "relative_path"})
CHOICES = ("adopt", "rejudge", "split", "keep_all")


class RelationDecisionError(ValueError):
    """关系决定无效、引用未知来源或会破坏既有决定。"""


class ConfirmationRequired(RelationDecisionError):
    """计划会让其他成员失去已指定的检索代表；必须显式确认后才能应用。"""

    def __init__(self, plan: ActionPlan) -> None:
        super().__init__(plan.confirmation_reason or plan.summary)
        self.plan = plan


def name_of(source: SourceRef) -> str:
    return (
        source.root_id
        if source.relative_path == "."
        else f"{source.root_id}:{source.relative_path}"
    )


@dataclass(frozen=True)
class PairRelation:
    """A → B 的候选关系或人工判断；只记录，不代表合并、排除或删除。"""

    before: SourceRef
    after: SourceRef
    relation: str
    source: Literal["model", "manual"]
    basis: str
    confidence: str | None = None

    def __post_init__(self) -> None:
        if self.before == self.after:
            raise RelationDecisionError("A 与 B 不能是同一项")
        if self.relation not in RELATIONS:
            raise RelationDecisionError(f"未知关系：{self.relation!r}")
        if self.source not in {"model", "manual"}:
            raise RelationDecisionError(f"来源须为 model 或 manual：{self.source!r}")
        if not isinstance(self.basis, str) or not self.basis.strip():
            raise RelationDecisionError("关系决定必须写明依据")
        if len(self.basis) > _MAX_BASIS_CHARS:
            raise RelationDecisionError(f"依据超过 {_MAX_BASIS_CHARS} 字符")
        if self.source == "model":
            if self.confidence not in CONFIDENCE:
                raise RelationDecisionError(f"模型建议须带有效置信度：{self.confidence!r}")
        elif self.confidence is not None:
            raise RelationDecisionError("人工判断不记录模型置信度")

    @property
    def pair(self) -> frozenset[SourceRef]:
        return frozenset((self.before, self.after))

    def to_json(self) -> dict[str, object]:
        return {
            "before": _source_json(self.before),
            "after": _source_json(self.after),
            "relation": self.relation,
            "source": self.source,
            "confidence": self.confidence,
            "basis": self.basis,
        }


def _source_json(source: SourceRef) -> dict[str, str]:
    return {"root_id": source.root_id, "relative_path": source.relative_path}


def _parse_source(raw: object, field: str) -> SourceRef:
    if not isinstance(raw, dict) or set(raw) != _SOURCE_KEYS:
        raise RelationDecisionError(f"{field} 须为只含 root_id、relative_path 的对象")
    if not all(isinstance(raw[key], str) for key in _SOURCE_KEYS):
        raise RelationDecisionError(f"{field} 的 root_id、relative_path 须为字符串")
    try:
        return SourceRef(raw["root_id"], raw["relative_path"])
    except ValueError as error:
        raise RelationDecisionError(f"{field} 无效：{error}") from error


def parse_pair_relation(raw: object) -> PairRelation:
    """严格解析：字段集合固定、类型固定、枚举有效；多余字段或缺字段一律拒绝。"""
    if not isinstance(raw, dict) or set(raw) != _KEYS:
        raise RelationDecisionError(f"关系决定的字段须恰为 {sorted(_KEYS)}")
    before = _parse_source(raw["before"], "before")
    after = _parse_source(raw["after"], "after")
    for key in ("relation", "source", "basis"):
        if not isinstance(raw[key], str):
            raise RelationDecisionError(f"{key} 须为字符串")
    confidence = raw["confidence"]
    if confidence is not None and not isinstance(confidence, str):
        raise RelationDecisionError("confidence 须为字符串或 null")
    try:
        return PairRelation(before, after, raw["relation"], raw["source"], raw["basis"], confidence)
    except RelationDecisionError as error:
        raise RelationDecisionError(f"关系决定无效：{error}") from error


def relations_of(decisions: ReviewDecisions, source: SourceRef) -> tuple[PairRelation, ...]:
    """与某一来源相关的全部关系记录（按记录顺序）。"""
    return tuple(item for item in decisions.relations if source in item.pair)


def relation_between(decisions: ReviewDecisions, a: SourceRef, b: SourceRef) -> PairRelation | None:
    wanted = frozenset((a, b))
    return next((item for item in decisions.relations if item.pair == wanted), None)


def record_relation(decisions: ReviewDecisions, relation: PairRelation) -> ReviewDecisions:
    """只记录关系：分组、检索代表、人工复核都不变；同一对（不分方向）只保留最新一条。"""
    return replace(
        decisions,
        relations=tuple(item for item in decisions.relations if item.pair != relation.pair)
        + (relation,),
    )


def check_pair_relations(decisions: ReviewDecisions) -> None:
    """决定校验的一部分：关系只能引用分组中的来源，且同一对只能有一条。"""
    known = {source for group in decisions.groups for source in group.members}
    seen: set[frozenset[SourceRef]] = set()
    for item in decisions.relations:
        if item.before not in known or item.after not in known:
            raise RelationDecisionError("关系决定引用了当前分组中不存在的来源")
        if item.pair in seen:
            raise RelationDecisionError(
                f"同一对重复记录：{name_of(item.before)} → {name_of(item.after)}"
            )
        seen.add(item.pair)


def model_basis(result: RelationResult) -> str:
    """随决定落盘的模型依据：只有本地确定性事实与证据编号，不含模型自由文本。

    模型 ``basis`` 可能引用原文，而决定文件承诺不含摘录；证据编号（``A<n>``/``B<n>``）对应
    本地片段序号，离线可复现。长度天然受限于片段数，仍按 ``_MAX_BASIS_CHARS`` 截断。
    """
    cited = sorted(
        {
            evidence
            for change in result.changes
            for evidence in (change.before_evidence, change.after_evidence)
            if evidence is not None
        },
        key=lambda evidence: (evidence[0], int(evidence[1:])),
    )
    parts = [
        f"模型建议（{CONFIDENCE_LABELS.get(result.confidence, result.confidence)}）",
        *result.local_support,
        f"引用证据 {'、'.join(cited)}" if cited else "引用概况证据（见分析记录）",
    ]
    return "；".join(parts)[:_MAX_BASIS_CHARS]


def from_model_result(before: SourceRef, after: SourceRef, result: RelationResult) -> PairRelation:
    """只允许采纳本地复核通过的模型建议；不可采纳的结果不能成为关系决定。"""
    if not result.adoptable:
        raise RelationDecisionError(
            "模型建议不可采纳（证据不足、与本地不一致或含越界表述），不能记录"
        )
    return PairRelation(
        before, after, result.relation, "model", model_basis(result), result.confidence
    )


@dataclass(frozen=True)
class ActionPlan:
    """预览：执行后的完整决定、变更与风险说明；应用前必须先展示给用户。"""

    kind: ActionKind
    summary: str
    changes: tuple[str, ...]
    warnings: tuple[str, ...]
    resulting: ReviewDecisions
    confirmation_reason: str | None = None

    @property
    def requires_confirmation(self) -> bool:
        return self.confirmation_reason is not None


def apply_plan(plan: ActionPlan, *, confirm: bool = False) -> ActionPlan:
    """requires_confirmation 的计划必须 confirm=True 才能应用；否则不会静默丢失代表。"""
    if plan.requires_confirmation and not confirm:
        raise ConfirmationRequired(plan)
    return plan


def group_of(decisions: ReviewDecisions, source: SourceRef) -> DecisionGroup | None:
    for group in decisions.groups:
        if source in group.members:
            return group
    return None


def _member(decisions: ReviewDecisions, source: SourceRef, label: str) -> DecisionGroup:
    group = group_of(decisions, source)
    if group is None:
        raise RelationDecisionError(f"{label}（{name_of(source)}）不在当前人工决定中")
    return group


def _regroup(
    decisions: ReviewDecisions,
    a: SourceRef,
    b: SourceRef,
    *,
    state_for: Callable[[DecisionGroup], GroupState],
    verifiable: Collection[SourceRef] | None,
    designate: bool = False,
) -> tuple[ReviewDecisions, list[str], list[str], str | None]:
    """A、B 各自成为单成员组；其余成员留在原组，人工复核、关系记录与决定顺序不变。

    ``designate`` 为保留全部：A、B 各自作为本组的检索代表（等价于用户明确指定两个单件代表）；
    拆组则只沿用原本就指定的代表，绝不自动指定。
    """
    if a == b:
        raise RelationDecisionError("A 与 B 不能是同一项")
    ga = _member(decisions, a, "A")
    gb = _member(decisions, b, "B")
    changes: list[str] = []
    warnings: list[str] = []
    reason: str | None = None
    groups: list[DecisionGroup] = []
    for group in decisions.groups:
        if group is ga or group is gb:
            remaining = tuple(m for m in group.members if m not in (a, b))
            if not remaining:
                changes.append(f"原组（{len(group.members)} 项）全部拆出，不再保留该组。")
                continue
            previous = group.representative
            lost = previous is not None and previous not in remaining
            representative = None if lost else previous
            if lost and previous is not None:
                text = (
                    f"原组其余 {len(remaining)} 项（{'、'.join(name_of(m) for m in remaining)}）"
                    f"将失去已人工指定的检索代表 {name_of(previous)}，导出结果可能变化；"
                    "请先人工指定新代表，或明确确认后再执行。"
                )
                warnings.append(text)
                reason = text if reason is None else f"{reason} {text}"
            groups.append(replace(group, members=remaining, representative=representative))
            changes.append(f"其余 {len(remaining)} 项保留在原组，状态与人工复核不变。")
        else:
            groups.append(group)
    for label, source, group in (("A", a, ga), ("B", b, gb)):
        state = state_for(group)
        if state != "pending" and verifiable is not None and source not in verifiable:
            raise RelationDecisionError(
                f"{label}（{name_of(source)}）无可核验指纹，必须保持待定，不能标为已审阅"
            )
        representative = (
            source if (designate and state != "pending") or group.representative == source else None
        )
        groups.append(DecisionGroup((source,), state, representative))
        if designate and representative is not None:
            changes.append(
                f"{label}（{name_of(source)}）成为独立组（{_STATE_LABELS[state]}），"
                "并作为该组的检索代表：导出时会被复制。"
            )
        else:
            changes.append(
                f"{label}（{name_of(source)}）成为独立组（{_STATE_LABELS[state]}）"
                + ("，沿用已指定的检索代表。" if representative else "；未自动指定检索代表。")
            )
    return replace(decisions, groups=tuple(groups)), changes, warnings, reason


_STATE_LABELS: dict[str, str] = {
    "pending": "待定",
    "reviewed": "已审阅",
    "supplement": "补充协议",
}


def plan_split(decisions: ReviewDecisions, a: SourceRef, b: SourceRef) -> ActionPlan:
    """拆组：A、B 各自独立，状态沿用原组；可跨组或原来同组。"""
    resulting, changes, warnings, reason = _regroup(
        decisions, a, b, state_for=lambda group: group.state, verifiable=None
    )
    return ActionPlan(
        "split",
        f"拆组：{name_of(a)} 与 {name_of(b)} 各自成为独立组；不改动文件。",
        tuple(changes),
        tuple(warnings),
        resulting,
        reason,
    )


def plan_keep_all(
    decisions: ReviewDecisions,
    a: SourceRef,
    b: SourceRef,
    *,
    verifiable: Collection[SourceRef] | None = None,
) -> ActionPlan:
    """保留全部：A、B 都作为已复核的独立成员并各自作为检索代表保留（仅指这两项）。

    等价于用户明确为两个单件组指定代表：预览与导出时这两项都会被复制；不排除任何一项，
    组外成员、状态与人工复核不变。
    """

    def state_for(group: DecisionGroup) -> GroupState:
        return "supplement" if group.state == "supplement" else "reviewed"

    resulting, changes, warnings, reason = _regroup(
        decisions, a, b, state_for=state_for, verifiable=verifiable, designate=True
    )
    return ActionPlan(
        "keep_all",
        f"保留全部：{name_of(a)} 与 {name_of(b)} 各自成为已审阅的独立成员并作为检索代表，"
        "导出时这两项都会被复制；不排除、不删除任何文件。",
        tuple(changes),
        tuple(warnings),
        resulting,
        reason,
    )


def plan_record_relation(decisions: ReviewDecisions, relation: PairRelation) -> ActionPlan:
    """只记录 A → B 的候选关系或人工判断：分组、选择、检索代表与人工复核都不变。"""
    _member(decisions, relation.before, "A")
    _member(decisions, relation.after, "B")
    label = "模型建议" if relation.source == "model" else "人工判断"
    return ActionPlan(
        "record_relation",
        f"记录{label}：{name_of(relation.before)} → {name_of(relation.after)}；"
        "不改变分组、选择或检索代表。",
        ("仅记录关系与依据，供后续人工处理；不改动任何文件。",),
        (),
        record_relation(decisions, relation),
    )


def plan_choice(
    decisions: ReviewDecisions,
    a: SourceRef,
    b: SourceRef,
    choice: str,
    relation: PairRelation | None = None,
    *,
    verifiable: Collection[SourceRef] | None = None,
) -> ActionPlan:
    """GUI/CLI 共用的入口：adopt/rejudge 只记录关系，split/keep_all 落实分组。"""
    if choice in ("adopt", "rejudge"):
        if relation is None:
            raise RelationDecisionError("采纳或改判必须提供关系记录")
        if relation.pair != frozenset((a, b)):
            raise RelationDecisionError("关系记录必须对应选中的 A 与 B")
        return plan_record_relation(decisions, relation)
    if choice == "split":
        return plan_split(decisions, a, b)
    if choice == "keep_all":
        return plan_keep_all(decisions, a, b, verifiable=verifiable)
    raise RelationDecisionError(f"未知操作：{choice!r}")


__all__ = [
    "CHOICES",
    "ActionKind",
    "ActionPlan",
    "ConfirmationRequired",
    "PairRelation",
    "RelationDecisionError",
    "apply_plan",
    "check_pair_relations",
    "from_model_result",
    "group_of",
    "name_of",
    "parse_pair_relation",
    "plan_choice",
    "plan_keep_all",
    "plan_record_relation",
    "plan_split",
    "record_relation",
    "relation_between",
    "relations_of",
]
