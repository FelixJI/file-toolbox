"""#193 关系决定（纯逻辑）：记录候选关系、拆组、保留全部；不静默丢失代表，不自动指定。"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from test_document_batch_relations import A, B, make_comparison, write_pair

from file_toolbox.cli.document_batch_export import ExportConfig, plan_export
from file_toolbox.core.document_batch import ReviewSession, RootMap, SourceRef
from file_toolbox.core.document_batch.decisions import (
    DecisionGroup,
    ReviewDecisions,
    draft_decisions,
    load_decisions,
    validate_decisions,
    write_decisions,
)
from file_toolbox.core.document_batch.relations import build_relation_request
from file_toolbox.core.document_batch.relations_decisions import (
    PairRelation,
    RelationDecisionError,
    apply_plan,
    check_pair_relations,
    from_model_result,
    group_of,
    plan_choice,
    plan_keep_all,
    plan_record_relation,
    plan_split,
    record_relation,
    relation_between,
)
from file_toolbox.core.document_batch.relations_result import ModelChange, RelationResult

C = SourceRef("r", "合同_V3.txt")
D = SourceRef("r", "附件.txt")


def _relation(before=A, after=B, relation="main_and_supplement", source="manual", confidence=None):
    return PairRelation(before, after, relation, source, "人工判断：互为补充", confidence)


def _decisions(*groups):
    return ReviewDecisions("batch", tuple(groups), ())


def _model_result(**overrides):
    base = {
        "request": build_relation_request(make_comparison()),
        "relation": "main_and_supplement",
        "basis": "A 为主协议，B 为补充协议",
        "confidence": "supported",
        "changes": (),
        "representative": "",
        "keep_together": (),
        "to_verify": (),
        "local_support": ("A1",),
        "conflicts": (),
        "out_of_scope": (),
        "notes": (),
        "cited": True,
    }
    base.update(overrides)
    if base.get("unresolved"):
        base["changes"] = (ModelChange("money", "A1", "B1", "说明", "to_verify", "缺证据"),)
        base.pop("unresolved")
    return RelationResult(**base)


def test_pair_relation_validation_and_round_trip():
    relation = _relation(source="model", confidence="supported")
    assert relation.pair == frozenset((A, B))
    assert relation.to_json()["source"] == "model"
    with pytest.raises(RelationDecisionError):
        PairRelation(A, A, "undetermined", "manual", "x", None)
    with pytest.raises(RelationDecisionError):
        PairRelation(A, B, "unknown", "manual", "x", None)
    with pytest.raises(RelationDecisionError):
        PairRelation(A, B, "main_and_supplement", "model", "x", None)  # 模型须带置信度
    with pytest.raises(RelationDecisionError):
        PairRelation(A, B, "main_and_supplement", "manual", "x", "supported")  # 人工不带置信度
    with pytest.raises(RelationDecisionError):
        PairRelation(A, B, "main_and_supplement", "manual", "  ", None)  # 依据不能为空


def test_record_relation_keeps_groups_and_replaces_same_pair():
    decisions = _decisions(DecisionGroup((A, B, C), "pending", None))
    updated = record_relation(decisions, _relation())
    assert updated.groups == decisions.groups  # 只记录关系：分组不变
    assert relation_between(updated, B, A) is updated.relations[0]  # 不分方向
    reversed_record = _relation(before=B, after=A)
    updated2 = record_relation(updated, reversed_record)
    assert len(updated2.relations) == 1 and updated2.relations[0].before == B
    assert decisions.relations == ()  # 输入不被修改


def test_check_pair_relations_rejects_unknown_and_duplicate():
    decisions = _decisions(DecisionGroup((A, B), "pending", None))
    check_pair_relations(record_relation(decisions, _relation()))
    with pytest.raises(RelationDecisionError):
        check_pair_relations(record_relation(decisions, _relation(before=C, after=D)))
    duplicated = replace(
        record_relation(decisions, _relation()),
        relations=(_relation(), _relation(before=B, after=A)),
    )
    with pytest.raises(RelationDecisionError):
        check_pair_relations(duplicated)


def test_from_model_result_requires_adoptable_and_persists_no_model_text():
    ok = from_model_result(A, B, _model_result())
    assert ok.source == "model" and ok.confidence == "supported"
    # 决定文件承诺不含摘录：模型自由文本不落盘，只留本地事实与证据编号。
    assert (
        "A 为主协议" not in ok.basis and "模型建议（有证据支持）" in ok.basis and "A1" in ok.basis
    )
    long = _model_result(
        basis="甲" * 5000,
        changes=(ModelChange("money", "A1", "B1", "说明", "verified", ""),),
    )
    recorded = from_model_result(A, B, long)
    assert "甲" not in recorded.basis and "A1、B1" in recorded.basis and len(recorded.basis) <= 2000
    for broken in (
        _model_result(confidence="weak"),
        _model_result(cited=False),
        _model_result(unresolved=1),
        _model_result(conflicts=("x",)),
        _model_result(relation="undetermined"),
    ):
        with pytest.raises(RelationDecisionError):
            from_model_result(A, B, broken)


def test_split_same_group_keeps_others_manual_reviews_and_immutability():
    reviews = (object(),)  # 只验证引用不变
    decisions = replace(_decisions(DecisionGroup((A, B, C), "reviewed", C)), manual_reviews=reviews)
    plan = plan_split(decisions, A, B)
    assert not plan.requires_confirmation  # C 仍是代表
    applied = apply_plan(plan).resulting
    assert applied.groups[0] == DecisionGroup((C,), "reviewed", C)
    assert {g.members for g in applied.groups[1:]} == {(A,), (B,)}
    assert all(g.representative is None for g in applied.groups[1:])
    assert applied.manual_reviews is reviews and applied.relations == decisions.relations
    assert decisions.groups[0].members == (A, B, C)  # 输入不变


def test_split_losing_representative_requires_explicit_confirmation():
    decisions = _decisions(DecisionGroup((A, B, C), "reviewed", A))
    plan = plan_split(decisions, A, B)
    assert plan.requires_confirmation and "检索代表" in plan.confirmation_reason
    with pytest.raises(RelationDecisionError):
        apply_plan(plan)  # 禁止静默丢失
    applied = apply_plan(plan, confirm=True).resulting
    assert applied.groups[0] == DecisionGroup((C,), "reviewed", None)  # 不自动指定


def test_split_cross_group_and_pending():
    decisions = _decisions(
        DecisionGroup((A, C), "reviewed", C), DecisionGroup((B, D), "reviewed", D)
    )
    plan = plan_split(decisions, A, B)
    assert not plan.requires_confirmation  # 剩余的 C、D 仍是各自组的代表
    applied = apply_plan(plan).resulting
    assert applied.groups[0] == DecisionGroup((C,), "reviewed", C)
    assert applied.groups[1] == DecisionGroup((D,), "reviewed", D)
    losing = plan_split(
        _decisions(DecisionGroup((A, C), "reviewed", A), DecisionGroup((B,), "reviewed", B)), A, B
    )
    assert losing.requires_confirmation  # 跨组拆出代表同样会提醒，不静默丢失
    pending = plan_split(_decisions(DecisionGroup((A, B), "pending", None)), A, B)
    assert all(g.state == "pending" for g in pending.resulting.groups)


def test_keep_all_designates_both_single_representatives_and_keeps_others():
    decisions = _decisions(DecisionGroup((A, B, C), "pending", None))
    plan = plan_keep_all(decisions, A, B)
    applied = apply_plan(plan).resulting
    # 等价于用户明确为两个单件组指定代表：预览/导出时两项都会被复制。
    assert DecisionGroup((A,), "reviewed", A) in applied.groups
    assert DecisionGroup((B,), "reviewed", B) in applied.groups
    assert applied.groups[0] == DecisionGroup((C,), "pending", None)  # 组外状态不变
    assert "导出时这两项都会被复制" in plan.summary
    assert any("导出时会被复制" in text for text in plan.changes)
    supplement = plan_keep_all(_decisions(DecisionGroup((A, B), "supplement", A)), A, B)
    assert {g.state for g in supplement.resulting.groups} == {"supplement"}
    assert all(g.representative == g.members[0] for g in supplement.resulting.groups)
    with pytest.raises(RelationDecisionError):
        plan_keep_all(decisions, A, B, verifiable=(C,))  # 无指纹者必须保持待定，不能指定代表


def test_plan_record_relation_never_changes_groups():
    decisions = _decisions(DecisionGroup((A, B, C), "reviewed", C))
    plan = plan_record_relation(decisions, _relation())
    assert apply_plan(plan).resulting.groups == decisions.groups
    assert apply_plan(plan).resulting.relations == (_relation(),)
    with pytest.raises(RelationDecisionError):
        plan_record_relation(decisions, _relation(before=A, after=D))  # D 不在决定中
    with pytest.raises(RelationDecisionError):
        plan_choice(decisions, A, B, "adopt")  # 采纳必须提供关系
    with pytest.raises(RelationDecisionError):
        plan_choice(decisions, A, B, "adopt", _relation(before=A, after=C))


def test_decisions_file_round_trip_and_backward_compatibility(tmp_path):
    write_pair(tmp_path)
    report = ReviewSession().build(RootMap({"r": tmp_path}))
    path = tmp_path / "decisions.json"
    base = draft_decisions(report)  # 覆盖全部材料的待定草稿
    assert all(g.state == "pending" for g in base.groups)
    write_decisions(path, report, base)
    old = json.loads(path.read_text(encoding="utf-8"))
    assert "relations" in old  # 新字段向后兼容：旧程序按子集读取
    old.pop("relations")
    path.write_text(json.dumps(old), encoding="utf-8")
    loaded = load_decisions(path, report)
    assert loaded.relations == ()
    with_relation = record_relation(base, _relation())
    path2 = tmp_path / "decisions2.json"  # 写入不覆盖已有文件
    write_decisions(path2, report, with_relation)
    reloaded = load_decisions(path2, report)
    assert reloaded.relations == (_relation(),)
    assert reloaded.groups == base.groups
    assert json.loads(path2.read_text(encoding="utf-8"))["relations"][0]["before"] == {
        "root_id": "r",
        "relative_path": "合同_V1.txt",
    }
    bad = json.loads(path2.read_text(encoding="utf-8"))
    bad["relations"][0]["after"]["relative_path"] = "不存在.txt"
    path2.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ValueError, match="不存在的来源"):
        load_decisions(path2, report)
    validate_decisions(report, reloaded)  # 关系校验已并入既有决定校验


def test_keep_all_round_trips_through_decisions_file_into_export_preview(
    tmp_path, tmp_path_factory
):
    """“保留全部”= 用户明确为两个单件组指定代表：GUI 写出的决定文件经 CLI 载入后预览两项均可复制。"""
    write_pair(tmp_path)
    roots = RootMap({"r": tmp_path})
    report = ReviewSession().build(roots)
    plan = plan_keep_all(draft_decisions(report), A, B)
    path = tmp_path / "decisions.json"
    write_decisions(path, report, apply_plan(plan).resulting)
    reloaded = load_decisions(path, report)  # CLI `--decisions` 路径
    validate_decisions(report, reloaded)
    singles = {g.members[0]: g.representative for g in reloaded.groups if g.members[0] in (A, B)}
    assert singles == {A: A, B: B}  # 两项各自为代表；独立.txt 仍是待定组（无自动指定）
    assert group_of(reloaded, SourceRef("r", "独立.txt")).representative is None
    preview = plan_export(
        roots, report, reloaded, ExportConfig(), tmp_path_factory.mktemp("export")
    )
    assert {i.source: i.status for i in preview.items if i.source in (A, B)} == {
        A: "publish",
        B: "publish",
    }
    assert len([i for i in preview.items if i.status == "publish"]) == 2
