"""导出计划/执行：只复制已确认的代表项；安全边界、重跑语义与报告内容。"""

from __future__ import annotations

import errno
import json
import os
import re
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from typer.testing import CliRunner

from file_toolbox.cli import document_batch_export as cli_export
from file_toolbox.cli.main import app
from file_toolbox.core.document_batch import (
    DEFAULT_REPORT_NAME,
    PUBLISH_DIR,
    REPORTS_DIR,
    DecisionGroup,
    ExportConfig,
    ExportResult,
    ManualReview,
    NamingRule,
    NamingRules,
    ReviewDecisions,
    ReviewReport,
    ReviewSession,
    RootMap,
    ScanCancelled,
    SourceRef,
    check_export_location,
    draft_decisions,
    execute_export,
    load_export_config,
    plan_export,
    validate_category,
    validate_report_name,
    write_decisions,
)
from file_toolbox.core.document_batch import export as export_module

TEXT = "Supplier shall respond within 24 hours; fee USD 500 per day at 15%."
SAMPLE = {
    "合同_V1.txt": TEXT,
    "合同_V2.txt": TEXT.replace("24", "36").replace("500", "700"),
    "补充协议.txt": "补充条款：付款期限延长至 60 天。",
    "独立.txt": "与其他材料无关的独立内容。",
    "'note.txt": "文件名以引号开头，报告里必须原样保留。",
}


def _write(root: Path, mapping: dict[str, str]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for name, body in mapping.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")


def _decide(
    report: ReviewReport,
    representatives: set[str] = frozenset(),
    supplements: set[str] = frozenset(),
) -> ReviewDecisions:
    """按文件名指定代表/补充协议；其余组保持待定。"""
    by_name = {doc.scan.source.relative_path: doc.scan.source for doc in report.documents}
    names = {source: source.relative_path for source in by_name.values()}
    groups: list[DecisionGroup] = []
    for group in draft_decisions(report).groups:
        representative = next((m for m in group.members if names[m] in representatives), None)
        if representative is not None:
            groups.append(DecisionGroup(group.members, "reviewed", representative))
        elif any(names[m] in supplements for m in group.members):
            groups.extend(
                DecisionGroup((m,), "supplement")
                if names[m] in supplements
                else DecisionGroup((m,))
                for m in group.members
            )
        else:
            groups.append(group)
    return ReviewDecisions(report.binding, tuple(groups))


@pytest.fixture
def batch(tmp_path: Path) -> SimpleNamespace:
    src = tmp_path / "src"
    _write(src, SAMPLE)
    roots = RootMap({"r": src})
    return SimpleNamespace(
        src=src,
        roots=roots,
        report=ReviewSession().build(roots),
        out=tmp_path / "out",
        config=ExportConfig(),
    )


def _entries_of(path: Path) -> dict[str, dict[str, object]]:
    rows = [json.loads(line) for line in path.read_text("utf-8").splitlines()]
    return {row["source"]["relative_path"]: row for row in rows if row["type"] == "export_entry"}


def _entries(result: ExportResult) -> dict[str, dict[str, object]]:
    assert result.report is not None
    return _entries_of(result.report)


# ------------------------------------------------------------------ 计划与执行


def test_plan_publishes_only_confirmed_items_and_report_is_exact(batch: SimpleNamespace) -> None:
    decisions = _decide(batch.report, {"合同_V1.txt", "独立.txt"}, {"补充协议.txt"})
    plan = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
    by = {item.source.relative_path: item for item in plan.items}
    assert by["合同_V1.txt"].status == "publish"
    assert by["合同_V1.txt"].target == f"{PUBLISH_DIR}/未分类/合同_V1.txt"
    assert (
        by["合同_V2.txt"].status == "skip" and by["合同_V2.txt"].reason_code == "not_representative"
    )
    assert by["补充协议.txt"].target == f"{PUBLISH_DIR}/补充协议/补充协议.txt"
    assert by["独立.txt"].selected and by["'note.txt"].reason_code == "pending_group"
    assert {item.source.relative_path for item in plan.candidates} == {
        "合同_V1.txt",
        "补充协议.txt",
        "独立.txt",
    }
    assert not batch.out.exists()  # 计划只读
    result = execute_export(plan, batch.roots)
    assert result.count("published") == 3 and result.count("skip") == 2 and not result.failed
    assert not result.report_reused and result.report is not None
    for name in ("合同_V1.txt", "补充协议.txt", "独立.txt"):
        folder = "补充协议" if name == "补充协议.txt" else "未分类"
        assert (batch.out / PUBLISH_DIR / folder / name).read_bytes() == (
            batch.src / name
        ).read_bytes()
    # 目录内只有 publish/、reports/ 与导出目录级排他锁的固定 sidecar（不删除，不进 publish）。
    assert sorted(p.name for p in batch.out.iterdir()) == [
        export_module._EXPORT_LOCK_SIDECAR + ".lock",
        PUBLISH_DIR,
        REPORTS_DIR,
    ]
    text = result.report.read_text("utf-8")
    assert str(batch.out) not in text and str(batch.src) not in text  # 无绝对路径
    assert "24 hours" not in text and "\\u0027" not in text and '\\"' not in text  # 无正文、无转义
    rows = [json.loads(line) for line in text.splitlines()]
    assert rows[0]["type"] == "export_header" and rows[0]["root_ids"] == ["r"]
    assert rows[-1] == {
        "type": "export_summary",
        "total": 5,
        "published": 3,
        "exists_same": 0,
        "conflict": 0,
        "skipped": 2,
        "unprocessed": 0,
        "failed": 0,
        "cancelled": False,
    }
    entries = _entries(result)
    assert "'note.txt" in entries  # 引号原样，不做表格转义
    v2 = entries["合同_V2.txt"]
    assert v2["status"] == "skip" and v2["reason_code"] == "not_representative"
    assert v2["group_members"] == ["r:合同_V1.txt", "r:合同_V2.txt"]
    assert v2["differences"][0]["other"] == "r:合同_V1.txt"
    assert entries["合同_V1.txt"]["target_sha256"] == entries["合同_V1.txt"]["source_sha256"]
    assert entries["补充协议.txt"]["category"] == "补充协议"
    assert entries["补充协议.txt"]["reason_code"] == "default_category"


def test_rerun_of_same_plan_skips_and_reuses_report(batch: SimpleNamespace) -> None:
    decisions = _decide(batch.report, {"合同_V1.txt", "独立.txt"})
    plan = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
    first = execute_export(plan, batch.roots)
    assert first.report is not None
    before = first.report.read_bytes()
    again = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
    assert {item.status for item in again.items} == {"exists_same", "skip"}
    assert len(again.candidates) == 2  # 同哈希目标进入执行只为复核
    second = execute_export(again, batch.roots)
    assert second.report_reused and second.report == first.report
    assert second.report.read_bytes() == before  # 不改写旧报告
    assert second.count("exists_same") == 2 and not second.failed


def test_cancelled_partial_run_completes_on_same_plan_retry(batch: SimpleNamespace) -> None:
    """取消后同计划重试必须补完，而不是把上次已提交的副本当成多余文件拒绝。"""
    decisions = _decide(batch.report, {"合同_V1.txt", "独立.txt"}, {"补充协议.txt"})
    plan = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
    ticks: list[str] = []

    def cancel_after_first_commit(current: int, total: int, message: str) -> None:
        ticks.append(message)
        if message.startswith("提交") and current == 1:
            batch.cancel = True

    batch.cancel = False
    result = execute_export(
        plan, batch.roots, progress=cancel_after_first_commit, cancel_check=lambda: batch.cancel
    )
    assert result.cancelled and result.count("published") == 1 and result.count("unprocessed") == 2
    assert all(
        item.reason_code == "cancelled" for item in result.items if item.status == "unprocessed"
    )
    assert result.report is not None and result.report.exists()
    assert sum(1 for _ in (batch.out / PUBLISH_DIR).rglob("*.txt")) == 1
    assert not [p for p in batch.out.iterdir() if p.name.startswith(".ft-staging-")]
    retry = execute_export(plan, batch.roots)
    assert not retry.cancelled and retry.count("exists_same") == 1 and retry.count("published") == 2
    assert {
        str(p.relative_to(batch.out / PUBLISH_DIR))
        for p in (batch.out / PUBLISH_DIR).rglob("*.txt")
    } == {
        str(Path("未分类") / "独立.txt"),
        str(Path("未分类") / "合同_V1.txt"),
        str(Path("补充协议") / "补充协议.txt"),
    }


def test_scan_cancelled_is_captured_in_result(
    batch: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """报告写入阶段观察到取消：已提交副本保留，清单不设取消检查地写完并记 cancelled。"""
    decisions = _decide(batch.report, {"独立.txt"})
    plan = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
    original = export_module._write_report
    calls = 0

    def flaky(*args: object, **kwargs: object) -> Path:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ScanCancelled
        return cast(Path, original(*args, **kwargs))

    monkeypatch.setattr(export_module, "_write_report", flaky)
    result = execute_export(plan, batch.roots)
    assert result.cancelled and result.report is not None and result.count("published") == 1
    assert result.failed and '"cancelled": true' in result.report.read_text("utf-8")
    assert calls == 2 and (batch.out / PUBLISH_DIR / "未分类" / "独立.txt").exists()


@pytest.mark.parametrize("interrupt", [ScanCancelled, KeyboardInterrupt])
def test_interrupt_after_first_commit_writes_committed_manifest(
    batch: SimpleNamespace, interrupt: type[BaseException]
) -> None:
    """首个提交后的进度回调抛出取消（含 CLI 的 Ctrl+C）：同一收尾，已提交清单落盘，
    不留下无报告的半成品；同计划重跑补完。"""
    plan = plan_export(
        batch.roots,
        batch.report,
        _decide(batch.report, {"合同_V1.txt", "独立.txt"}, {"补充协议.txt"}),
        batch.config,
        batch.out,
    )

    def raise_after_first_commit(current: int, total: int, message: str) -> None:
        if message.startswith("提交") and current == 1:
            raise interrupt

    result = execute_export(plan, batch.roots, progress=raise_after_first_commit)
    assert result.cancelled and result.count("published") == 1 and result.count("unprocessed") == 2
    assert result.report is not None and result.report.name == DEFAULT_REPORT_NAME
    entries = _entries(result)
    assert [name for name, row in entries.items() if row["status"] == "published"] == [
        "合同_V1.txt"
    ]
    assert all(
        row["reason_code"] == "cancelled"
        for row in entries.values()
        if row["status"] == "unprocessed"
    )
    assert [p.name for p in (batch.out / PUBLISH_DIR).rglob("*.txt")] == ["合同_V1.txt"]
    assert not [p for p in batch.out.iterdir() if p.name.startswith(".ft-staging-")]
    retry = execute_export(plan, batch.roots)
    assert not retry.cancelled and retry.count("exists_same") == 1 and retry.count("published") == 2


@pytest.mark.parametrize("interrupt", [ScanCancelled, KeyboardInterrupt])
def test_interrupt_during_report_writes_committed_manifest(
    batch: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, interrupt: type[BaseException]
) -> None:
    """报告写入阶段观察到的取消（含 Ctrl+C）：已提交副本保留，清单不设取消检查地写完。"""
    plan = plan_export(
        batch.roots, batch.report, _decide(batch.report, {"独立.txt"}), batch.config, batch.out
    )
    original = export_module._write_report
    calls = 0

    def flaky(*args: object, **kwargs: object) -> Path:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise interrupt
        return cast(Path, original(*args, **kwargs))

    monkeypatch.setattr(export_module, "_write_report", flaky)
    result = execute_export(plan, batch.roots)
    assert result.cancelled and result.report is not None and result.count("published") == 1
    assert result.failed and '"cancelled": true' in result.report.read_text("utf-8")
    assert calls == 2 and (batch.out / PUBLISH_DIR / "未分类" / "独立.txt").exists()
    assert _entries(result)["独立.txt"]["status"] == "published"


def test_publish_only_waits_for_explicit_confirmation(batch: SimpleNamespace) -> None:
    """导出必须显式给出人工决定；没有 --decisions 不会替用户选版本，也不写任何文件。"""
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["document-batch", "--root", f"r={batch.src}", "--export-dir", str(batch.out)],
    )
    assert result.exit_code != 0 and not batch.out.exists()
    assert "--decisions" in result.output or "--decisions" in str(result.exception)


# ------------------------------------------------------------------ 已有批次与重跑


def test_selection_change_refused_before_writing(batch: SimpleNamespace) -> None:
    first = _decide(batch.report, {"合同_V1.txt", "独立.txt"})
    execute_export(
        plan_export(batch.roots, batch.report, first, batch.config, batch.out), batch.roots
    )
    before = {p: p.read_bytes() for p in (batch.out / PUBLISH_DIR).rglob("*") if p.is_file()}
    changed = _decide(batch.report, {"合同_V2.txt", "独立.txt"})
    plan = plan_export(batch.roots, batch.report, changed, batch.config, batch.out)
    for name in (DEFAULT_REPORT_NAME, "other.jsonl"):
        with pytest.raises(ValueError, match="选版或分类已变化.*r:合同_V1.txt.*当前计划未选中"):
            execute_export(plan, batch.roots, report_name=name)
    assert {
        p: p.read_bytes() for p in (batch.out / PUBLISH_DIR).rglob("*") if p.is_file()
    } == before
    assert not [p for p in batch.out.iterdir() if p.name.startswith(".ft-staging-")]


def test_extra_file_in_publish_refused(batch: SimpleNamespace) -> None:
    plan = plan_export(
        batch.roots, batch.report, _decide(batch.report, {"独立.txt"}), batch.config, batch.out
    )
    execute_export(plan, batch.roots)
    (batch.out / PUBLISH_DIR / "未分类" / "多余.txt").write_text("extra", encoding="utf-8")
    with pytest.raises(ValueError, match="1 个不在当前计划中的文件"):
        execute_export(plan, batch.roots)


def test_link_inside_publish_refused(batch: SimpleNamespace, tmp_path: Path) -> None:
    plan = plan_export(
        batch.roots, batch.report, _decide(batch.report, {"独立.txt"}), batch.config, batch.out
    )
    execute_export(plan, batch.roots)
    target = tmp_path / "elsewhere"
    target.mkdir()
    link = batch.out / PUBLISH_DIR / "未分类" / "link"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))  # type: ignore[attr-defined]
    else:
        link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="publish 内含链接"):
        execute_export(plan, batch.roots)
    link.rmdir() if os.name == "nt" else link.unlink()


@pytest.mark.parametrize("variant", ["同名.txt", "同名.TXT", "同名.txt/子目录/材料.txt"])
def test_multi_root_same_target_never_writes(batch: SimpleNamespace, variant: str) -> None:
    """多根同路径（含仅大小写不同）映射到同一目标：计划即冲突，执行一个都不写。"""
    if variant == "同名.TXT" and os.name != "nt":
        pytest.skip("仅 Windows 文件名大小写不敏感")
    r1, r2 = batch.src.parent / "r1", batch.src.parent / "r2"
    _write(r1, {"同名.txt": TEXT})
    _write(r2, {variant: "完全不同的内容，没有任何重叠的条款，各自单独成组。"})
    roots = RootMap({"r1": r1, "r2": r2})
    report = ReviewSession().build(roots)
    groups = tuple(
        DecisionGroup(group.members, "reviewed", group.members[0])
        for group in draft_decisions(report).groups
    )
    assert len(groups) == 2
    decisions = ReviewDecisions(report.binding, groups)
    plan = plan_export(roots, report, decisions, batch.config, batch.out)
    assert plan.count("conflict") == 2 and not plan.candidates
    assert {item.reason_code for item in plan.items} == {"target_collision"}
    result = execute_export(plan, batch.roots.__class__({"r1": r1, "r2": r2}))
    assert result.failed and result.count("conflict") == 2 and result.count("published") == 0
    assert not (batch.out / PUBLISH_DIR / "未分类").exists() or not any(
        (batch.out / PUBLISH_DIR / "未分类").iterdir()
    )
    # 同计划重跑：同样的冲突不算新变化，不被误拒，仍不写入。
    again = execute_export(plan, roots)
    assert (
        again.report_reused
        and again.count("conflict") == 2
        and not any((batch.out / PUBLISH_DIR).rglob("*.txt"))
    )


def test_conflict_never_overwrites_even_if_target_vanishes(batch: SimpleNamespace) -> None:
    target = batch.out / PUBLISH_DIR / "未分类" / "合同_V1.txt"
    target.parent.mkdir(parents=True)
    target.write_text(" someone else's file ", encoding="utf-8")
    previewed = plan_export(
        batch.roots, batch.report, _decide(batch.report, {"合同_V1.txt"}), batch.config, batch.out
    )
    assert previewed.conflicts and not previewed.candidates
    result = execute_export(previewed, batch.roots)
    assert result.count("conflict") == 1 and target.read_text("utf-8") == " someone else's file "
    target.write_text("a different conflict", encoding="utf-8")
    changed = execute_export(previewed, batch.roots)
    assert not changed.report_reused and changed.report != result.report
    item = next(i for i in changed.items if i.status == "conflict")
    assert _entries(changed)["合同_V1.txt"]["target_sha256"] == item.target_sha256
    assert _entries(result)["合同_V1.txt"]["target_sha256"] != item.target_sha256
    assert execute_export(previewed, batch.roots).report == changed.report
    assert target.read_text("utf-8") == "a different conflict"
    # 预览后目标被删：仍按预览冲突处理，不升级为写入。
    target.unlink()
    again = execute_export(previewed, batch.roots)
    assert again.count("conflict") == 1 and not target.exists()
    assert "仍按预览冲突处理" in next(i for i in again.items if i.status == "conflict").reason


def test_exists_same_target_deleted_after_plan_is_unprocessed(batch: SimpleNamespace) -> None:
    decisions = _decide(batch.report, {"独立.txt"})
    execute_export(
        plan_export(batch.roots, batch.report, decisions, batch.config, batch.out), batch.roots
    )
    plan = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
    assert plan.items[0].status in ("publish", "exists_same", "skip")
    target = batch.out / PUBLISH_DIR / "未分类" / "独立.txt"
    target.unlink()
    result = execute_export(plan, batch.roots)
    item = next(item for item in result.items if item.source.relative_path == "独立.txt")
    assert item.status == "unprocessed" and item.reason_code == "target_changed"
    assert not target.exists() and result.failed


def test_published_copy_deleted_then_same_plan_rerun_republishes(batch: SimpleNamespace) -> None:
    """已发布副本被删：同计划重跑视为补提交重新复制（报告记 published），不报错。"""
    decisions = _decide(batch.report, {"合同_V1.txt", "独立.txt"})
    plan = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
    first = execute_export(plan, batch.roots)
    assert first.report is not None
    (batch.out / PUBLISH_DIR / "未分类" / "独立.txt").unlink()
    again = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
    assert {item.status for item in again.items} == {"publish", "exists_same", "skip"}
    second = execute_export(again, batch.roots)
    assert not second.report_reused and second.report is not None
    assert second.report.name != first.report.name  # 不覆盖旧报告
    assert second.count("published") == 1 and second.count("exists_same") == 1
    assert (batch.out / PUBLISH_DIR / "未分类" / "独立.txt").read_bytes() == (
        batch.src / "独立.txt"
    ).read_bytes()
    third = execute_export(again, batch.roots)
    assert third.report_reused and third.count("exists_same") == 2  # 两份报告合并后仍一致


@pytest.mark.parametrize(
    "damage",
    ["empty", "garbage", "schema", "header", "truncated", "total", "metadata", "fields", "roots"],
)
def test_damaged_previous_report_refuses(batch: SimpleNamespace, damage: str) -> None:
    plan = plan_export(
        batch.roots, batch.report, _decide(batch.report, {"独立.txt"}), batch.config, batch.out
    )
    result = execute_export(plan, batch.roots)
    assert result.report is not None
    rows = result.report.read_text("utf-8").splitlines()
    summary = json.loads(rows[-1])
    broken = {
        "empty": "",
        "garbage": "not json",
        "schema": "\n".join(
            [
                json.dumps(
                    {
                        "type": "export_header",
                        "schema_version": 99,
                        "report_name": "x",
                        "root_ids": [],
                    }
                ),
                *rows[1:],
            ]
        ),
        "header": "\n".join([json.dumps({"type": "something_else"}), *rows[1:]]),
        "truncated": "\n".join(rows[:-2]),  # 缺结尾汇总
        "total": "\n".join([*rows[:-1], json.dumps({**summary, "total": 99})]),
        "metadata": "\n".join(
            [rows[0], json.dumps({**json.loads(rows[1]), "manual_review": "approved"}), *rows[2:]]
        ),
        "fields": "\n".join(  # 命名字段损坏（不是对象）同样拒绝核对
            [rows[0], json.dumps({**json.loads(rows[1]), "fields": "合同编号=old"}), *rows[2:]]
        ),
        "roots": "\n".join(  # 报告头的来源根与条目对不上
            [json.dumps({**json.loads(rows[0]), "root_ids": []}), *rows[1:]]
        ),
    }[damage]
    result.report.write_text(broken, encoding="utf-8")
    with pytest.raises(ValueError, match="无法核对"):
        execute_export(plan, batch.roots)
    # 只剩头（没有任何条目）同样拒绝，不会被当成“没有报告”。
    result.report.write_text(rows[0], encoding="utf-8")
    with pytest.raises(ValueError, match="无法核对"):
        execute_export(plan, batch.roots)


def test_naming_field_change_refuses_to_reuse_report(
    batch: SimpleNamespace, tmp_path: Path
) -> None:
    """命名规则里的人工字段（合同编号）从 old 改成 new 后，代表、文件与目标都没变：只有
    指纹/目标/分组检查会沿用旧报告并静默丢掉最新字段。须拒绝并要求新批次目录。"""
    source = SourceRef("r", "独立.txt")

    def reviewed(contract: str) -> ReviewReport:
        rules = NamingRules(manual={source: {"contract_id": contract}})
        return ReviewSession().build(batch.roots, rules=rules)

    old = reviewed("old")
    first = execute_export(
        plan_export(batch.roots, old, _decide(old, {"独立.txt"}), batch.config, batch.out),
        batch.roots,
    )
    assert _entries(first)["独立.txt"]["fields"]["contract_id"] == {
        "value": "old",
        "source": "manual",
        "conflict": False,
    }
    new = reviewed("new")
    again = plan_export(batch.roots, new, _decide(new, {"独立.txt"}), batch.config, batch.out)
    with pytest.raises(ValueError, match="命名字段或分类已变化：r:独立.txt 的 contract_id；"):
        execute_export(again, batch.roots)
    assert sorted(p.name for p in (batch.out / REPORTS_DIR).iterdir()) == [DEFAULT_REPORT_NAME]
    fresh = execute_export(
        plan_export(batch.roots, new, _decide(new, {"独立.txt"}), batch.config, tmp_path / "fresh"),
        batch.roots,
    )
    assert _entries(fresh)["独立.txt"]["fields"]["contract_id"]["value"] == "new"


def test_report_fallback_names_stay_unique_within_a_second(
    batch: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """默认报告已存在且同一秒内连续补写两份：秒级时间戳的备用名会撞名，第二次在副本提交
    后报错。备用名须继续排他尝试且不覆盖旧报告；长中文名也要受字节长度约束。"""
    monkeypatch.setattr(export_module.time, "strftime", lambda *_: "20260101-000000")
    decisions = _decide(batch.report, {"独立.txt"})
    plan = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
    names = [execute_export(plan, batch.roots).report]
    for _ in range(2):
        (batch.out / PUBLISH_DIR / "未分类" / "独立.txt").unlink()
        again = execute_export(plan, batch.roots)
        assert again.count("published") == 1 and not again.report_reused
        names.append(again.report)
    assert names[0] is not None and names[1] is not None and names[2] is not None
    assert [path.name for path in names] == [
        "export.jsonl",
        "export-20260101-000000.jsonl",
        "export-20260101-000000-1.jsonl",
    ]
    assert sorted(p.name for p in (batch.out / REPORTS_DIR).iterdir()) == sorted(
        path.name for path in names
    )
    long_name = "合" * 64 + ".jsonl"  # 198 字节：合法，但备用名后缀会超出上限
    long_plan = plan_export(batch.roots, batch.report, decisions, batch.config, tmp_path / "long")
    execute_export(long_plan, batch.roots, report_name=long_name)
    (tmp_path / "long" / PUBLISH_DIR / "未分类" / "独立.txt").unlink()
    fallback = execute_export(long_plan, batch.roots).report
    assert fallback is not None and fallback.name != long_name
    assert len(fallback.name.encode("utf-8")) <= export_module._REPORT_NAME_MAX_BYTES
    assert (tmp_path / "long" / REPORTS_DIR / long_name).exists()


def test_concurrent_exports_to_same_dir_are_serialized(batch: SimpleNamespace) -> None:
    """两个执行器同时向同一目录导出不同选版（V1 与 V2）：目录级排他锁覆盖批次核对、提交
    与报告落盘。后到者等锁后被批次检查拒绝，publish 只含一个版本、只有一份报告。"""
    holding, release = threading.Event(), threading.Event()
    results: dict[str, object] = {}

    def run(version: str, gate: threading.Event | None) -> None:
        def progress(current: int, _total: int, message: str) -> None:
            if gate is not None and message.startswith("提交"):
                gate.set()  # 持锁期间停在提交后、报告落盘前
                assert release.wait(20)

        decisions = _decide(batch.report, {version})
        plan = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
        try:
            results[version] = execute_export(plan, batch.roots, progress=progress)
        except ValueError as error:
            results[version] = error

    first = threading.Thread(target=run, args=("合同_V1.txt", holding))
    second = threading.Thread(target=run, args=("合同_V2.txt", None))
    first.start()
    assert holding.wait(20)
    second.start()
    second.join(1.0)
    assert second.is_alive() and results == {}  # 第二个执行器在等锁，不得越过批次检查
    release.set()
    first.join(20)
    second.join(20)
    assert not first.is_alive() and not second.is_alive()
    winner = [key for key, value in results.items() if isinstance(value, ExportResult)]
    loser = [value for value in results.values() if isinstance(value, ValueError)]
    assert winner == ["合同_V1.txt"] and len(loser) == 1 and "新批次目录" in str(loser[0])
    assert cast(ExportResult, results["合同_V1.txt"]).count("published") == 1
    published = sorted(p.name for p in (batch.out / PUBLISH_DIR).rglob("*") if p.is_file())
    assert published == ["合同_V1.txt"]
    assert [p.name for p in (batch.out / REPORTS_DIR).iterdir()] == [DEFAULT_REPORT_NAME]
    assert sorted(p.name for p in batch.out.iterdir()) == [
        export_module._EXPORT_LOCK_SIDECAR + ".lock",
        PUBLISH_DIR,
        REPORTS_DIR,
    ]


def test_lock_sidecar_link_is_refused(batch: SimpleNamespace) -> None:
    """锁 sidecar 若是链接或非普通文件（两个进程可能各锁各的文件），拒绝而不是静默不加锁。"""
    decisions = _decide(batch.report, {"独立.txt"})
    plan = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
    batch.out.mkdir(parents=True)
    sidecar = batch.out / (export_module._EXPORT_LOCK_SIDECAR + ".lock")
    sidecar.mkdir()  # 非普通文件
    with pytest.raises(ValueError, match="事务锁文件是链接或非普通文件"):
        execute_export(plan, batch.roots)
    sidecar.rmdir()
    try:
        sidecar.symlink_to(batch.out / "elsewhere.lock")
    except OSError:
        pytest.skip("当前系统不允许创建符号链接")
    with pytest.raises(ValueError, match="事务锁文件是链接或非普通文件"):
        execute_export(plan, batch.roots)
    assert not (batch.out / PUBLISH_DIR / "未分类" / "独立.txt").exists()


@pytest.mark.parametrize(
    ("change", "label"),
    [
        ("default_category", "缺省分类"),
        ("category_field", "分类字段"),
        ("rule_version", "规则版本"),
        ("root_ids", "来源根"),
    ],
)
def test_header_binding_change_refuses_to_reuse_report(
    batch: SimpleNamespace, change: str, label: str
) -> None:
    """报告头绑定的规则版本、来源根与分类配置是批次的一部分：与旧报告不同时不能沿用
    （即使条目的选版、指纹与分组都没变），要求新批次目录；报告之间头部矛盾同样拒绝。"""
    decisions = _decide(batch.report, {"独立.txt"})
    first = execute_export(
        plan_export(batch.roots, batch.report, decisions, batch.config, batch.out), batch.roots
    )
    assert first.report is not None and first.count("published") == 1
    plan = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
    if change == "rule_version":
        plan = replace(plan, binding=replace(plan.binding, rule_version="0"))
    elif change == "root_ids":
        plan = replace(plan, binding=replace(plan.binding, root_ids=("r", "q")))
    else:
        config = replace(batch.config, **{change: "kind" if change == "category_field" else "其他"})
        plan = plan_export(batch.roots, batch.report, decisions, config, batch.out)
    with pytest.raises(ValueError, match=f"已有导出报告的{label}与当前不同"):
        execute_export(plan, batch.roots)
    assert [p.name for p in (batch.out / REPORTS_DIR).iterdir()] == [DEFAULT_REPORT_NAME]
    # 纯跳过重跑也不能挑一份头部与当前矛盾的旧报告来沿用。
    if change == "rule_version":
        rows = first.report.read_text("utf-8").splitlines()
        (batch.out / REPORTS_DIR / "other.jsonl").write_text(
            "\n".join([json.dumps({**json.loads(rows[0]), "rule_version": "0"}), *rows[1:]]),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="彼此不一致"):
            execute_export(
                plan_export(batch.roots, batch.report, decisions, batch.config, batch.out),
                batch.roots,
            )


def test_failed_rerun_is_not_reported_as_reused(batch: SimpleNamespace, monkeypatch) -> None:
    """NAS 断开式的全失败重跑不能冒充“全部同哈希”：必须落盘本次失败报告。"""
    plan = plan_export(
        batch.roots,
        batch.report,
        _decide(batch.report, {"合同_V1.txt", "独立.txt"}),
        batch.config,
        batch.out,
    )
    first = execute_export(plan, batch.roots)
    assert first.report is not None and not first.report_reused

    def disconnected(*_args: object, **_kwargs: object) -> int:
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(export_module, "stream_scan_copy", disconnected)
    again = plan_export(
        batch.roots,
        batch.report,
        _decide(batch.report, {"合同_V1.txt", "独立.txt"}),
        batch.config,
        batch.out,
    )
    second = execute_export(again, batch.roots)
    assert second.failed and second.count("failed") == 2 and not second.report_reused
    assert second.report is not None and second.report != first.report and second.report.exists()
    assert first.report.read_bytes() == first.report.read_bytes()
    monkeypatch.undo()
    third = execute_export(again, batch.roots)
    assert third.report_reused and not third.failed


def test_previous_failed_then_same_plan_rerun_completes(
    batch: SimpleNamespace, monkeypatch
) -> None:
    """上次因 NAS 断开而 failed 的条目，同计划重跑只允许同目标同指纹的补提交。"""
    plan = plan_export(
        batch.roots,
        batch.report,
        _decide(batch.report, {"合同_V1.txt", "独立.txt"}),
        batch.config,
        batch.out,
    )
    original = export_module.stream_scan_copy

    def flaky(roots, record, write, **kwargs):  # type: ignore[no-untyped-def]
        if record.source.relative_path == "合同_V1.txt":
            raise OSError(errno.EIO, "I/O error")
        return original(roots, record, write, **kwargs)

    monkeypatch.setattr(export_module, "stream_scan_copy", flaky)
    first = execute_export(plan, batch.roots)
    monkeypatch.undo()
    assert first.count("failed") == 1 and first.count("published") == 1 and not first.report_reused
    failed = next(item for item in first.items if item.status == "failed")
    assert failed.reason_code == "write_failed" and failed.error == "write_failed"
    again = plan_export(
        batch.roots,
        batch.report,
        _decide(batch.report, {"合同_V1.txt", "独立.txt"}),
        batch.config,
        batch.out,
    )
    assert {item.status for item in again.items} == {"publish", "exists_same", "skip"}
    second = execute_export(again, batch.roots)
    assert second.count("published") == 1 and second.count("exists_same") == 1
    assert not second.failed and not second.report_reused
    assert (batch.out / PUBLISH_DIR / "未分类" / "合同_V1.txt").exists()


# ------------------------------------------------------------------ 安全边界与拒绝


def test_source_changed_after_plan_fails_without_writing(batch: SimpleNamespace) -> None:
    plan = plan_export(
        batch.roots, batch.report, _decide(batch.report, {"独立.txt"}), batch.config, batch.out
    )
    (batch.src / "独立.txt").write_text("changed after preview", encoding="utf-8")
    result = execute_export(plan, batch.roots)
    item = next(item for item in result.items if item.source.relative_path == "独立.txt")
    assert item.status == "failed" and item.reason_code == "source_changed"
    assert not any((batch.out / PUBLISH_DIR).rglob("*.txt")) and result.failed


def test_category_invalid_is_unprocessed(tmp_path: Path) -> None:
    long_name = "A" * 65 + ".txt"
    src = tmp_path / "src"
    _write(src, {long_name: TEXT, "b.txt": TEXT.replace("24", "36")})
    roots = RootMap({"r": src})
    rules = NamingRules(
        rules=(NamingRule("cat", "filename", re.compile(r"^(?P<category>.+)\.txt$")),)
    )
    report = ReviewSession().build(roots, rules=rules)
    groups = tuple(
        DecisionGroup(group.members, "reviewed", group.members[0])
        for group in draft_decisions(report).groups
    )
    plan = plan_export(
        roots,
        report,
        ReviewDecisions(report.binding, groups),
        ExportConfig(category_field="category"),
        tmp_path / "out",
    )
    by = {item.source.relative_path: item for item in plan.items}
    assert by[long_name].status == "unprocessed" and by[long_name].reason_code == "category_invalid"
    assert by[long_name].target is None and not plan.candidates
    result = execute_export(plan, roots)
    assert result.failed and _entries(result)[long_name]["reason_code"] == "category_invalid"
    assert result.count("unprocessed") == 1 and not any(
        (tmp_path / "out" / PUBLISH_DIR).rglob("*.txt")
    )


@pytest.mark.parametrize("subdir", [PUBLISH_DIR, f"{REPORTS_DIR}/nested"])
def test_reject_batch_inside_existing_output(batch: SimpleNamespace, subdir: str) -> None:
    decisions = _decide(batch.report, {"独立.txt"})
    plan = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
    nested = batch.out / subdir
    early = plan_export(batch.roots, batch.report, decisions, batch.config, nested)
    assert not execute_export(plan, batch.roots).failed
    with pytest.raises(ValueError, match="已有批次"):
        execute_export(early, batch.roots)
    with pytest.raises(ValueError, match="已有批次"):
        check_export_location(batch.roots, nested)
    assert not (nested / PUBLISH_DIR).exists()


def test_category_and_report_name_validation() -> None:
    for bad in ("", " a", "a ", "x" * 65, ".", "..", "a/b", "a\\b", "a:b", "a.", "CON"):
        with pytest.raises(ValueError):
            validate_category(bad)
    for bad in ("", "a.jsonl ", "a/b.jsonl", "a.txt", ".a.jsonl", "a\nb.jsonl"):
        with pytest.raises(ValueError):
            validate_report_name(bad)
    # 长度按 UTF-8 字节算：超长或不可编码的名字在副本提交后才落盘失败会丢清单，须提前拒绝。
    with pytest.raises(ValueError, match="不可编码"):
        validate_report_name("bad\udcff.jsonl")
    for bad in ("a" * 195 + ".jsonl", "合" * 65 + ".jsonl"):  # 201 字节
        with pytest.raises(ValueError, match="报告名过长"):
            validate_report_name(bad)
    assert validate_report_name("a" * 194 + ".jsonl") == "a" * 194 + ".jsonl"  # 恰 200 字节
    assert validate_report_name("export.jsonl") == "export.jsonl"


def test_overlong_report_name_is_rejected_before_any_commit(batch: SimpleNamespace) -> None:
    decisions = _decide(batch.report, {"独立.txt"})
    plan = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)
    with pytest.raises(ValueError, match="报告名过长"):
        execute_export(plan, batch.roots, report_name="合" * 70 + ".jsonl")
    assert not (batch.out / PUBLISH_DIR).exists()  # 没有副本提交后才失败的问题


@pytest.mark.parametrize(
    "make_out",
    [
        pytest.param(lambda src, tmp: src / "out", id="inside-root"),
        pytest.param(lambda src, tmp: tmp, id="root-inside-out"),
    ],
)
def test_export_dir_crossing_root_is_rejected(tmp_path: Path, make_out) -> None:  # type: ignore[no-untyped-def]
    src = tmp_path / "src"
    _write(src, {"a.txt": TEXT})
    with pytest.raises(ValueError, match="交叉"):
        check_export_location(RootMap({"r": src}), make_out(src, tmp_path))


def test_nearest_existing_walks_up_to_anchor(monkeypatch, tmp_path: Path) -> None:
    assert export_module._nearest_existing(tmp_path / "a" / "b") == tmp_path.resolve()
    monkeypatch.setattr(os.path, "lexists", lambda _path: False)
    assert export_module._nearest_existing(tmp_path / "a" / "b") == Path(tmp_path.anchor).resolve()
    monkeypatch.setattr(
        Path, "resolve", lambda self, **_k: (_ for _ in ()).throw(OSError(errno.EACCES, "denied"))
    )
    with pytest.raises(ValueError, match="当前不可访问"):
        export_module._nearest_existing(tmp_path / "a")
    monkeypatch.setattr(export_module, "_MAX_ANCESTORS", 2)
    with pytest.raises(ValueError, match="层级过深"):
        export_module._nearest_existing(tmp_path / "a" / "b" / "c" / "d")


def test_load_export_config_validates(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {"schema_version": 1, "type": "document_export_config", "default_category": "合同"}
        ),
        encoding="utf-8",
    )
    config = load_export_config(path)
    assert config.default_category == "合同" and config.supplement_category == "补充协议"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "type": "document_export_config",
                "manual": [{"root_id": "r", "relative_path": "a.txt", "category": "x" * 65}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="1–64"):
        load_export_config(path)
    example = load_export_config(
        Path(__file__).parent.parent / "docs" / "document_batch_export.example.json"
    )
    assert example.default_category == "合同" and len(example.manual) == 1


# ------------------------------------------------------------------ CLI


def test_cli_executes_only_confirmed_and_exit_codes(batch: SimpleNamespace) -> None:
    decisions_path = batch.src.parent / "decisions.json"
    write_decisions(decisions_path, batch.report, _decide(batch.report, {"独立.txt"}))
    runner = CliRunner()
    args = [
        "document-batch",
        "--root",
        f"r={batch.src}",
        "--review",
        "--decisions",
        str(decisions_path),
        "--export-dir",
        str(batch.out),
    ]
    preview = runner.invoke(app, args)
    assert preview.exit_code == 0 and not batch.out.exists()
    done = runner.invoke(app, [*args, "--yes"])
    assert done.exit_code == 0, done.output
    assert (batch.out / PUBLISH_DIR / "未分类" / "独立.txt").exists()
    rerun = runner.invoke(app, [*args, "--yes"])
    assert rerun.exit_code == 0 and "沿用已有报告" in rerun.output
    # 已发布副本被换成别的内容：同计划 --yes 不得覆盖，非零退出并指出冲突项。
    (batch.out / PUBLISH_DIR / "未分类" / "独立.txt").write_text("replaced", encoding="utf-8")
    tampered = runner.invoke(app, [*args, "--yes"])
    assert tampered.exit_code == 1 and "冲突" in tampered.output
    assert (batch.out / PUBLISH_DIR / "未分类" / "独立.txt").read_text("utf-8") == "replaced"


def test_cli_keyboard_interrupt_keeps_committed_manifest(
    batch: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI 执行中 Ctrl+C：命令按取消非零退出，但已提交清单落盘而非无报告的半成品；
    同计划重跑补完。"""
    decisions_path = batch.src.parent / "decisions.json"
    write_decisions(
        decisions_path, batch.report, _decide(batch.report, {"合同_V1.txt", "独立.txt"})
    )
    runner = CliRunner()
    args = [
        "document-batch",
        "--root",
        f"r={batch.src}",
        "--review",
        "--decisions",
        str(decisions_path),
        "--export-dir",
        str(batch.out),
        "--yes",
    ]
    assert runner.invoke(app, args[:-1]).exit_code == 0 and not batch.out.exists()
    real = cli_export.execute_export

    def interrupting(plan, roots, *, report_name, progress, cancel_check=None):  # type: ignore[no-untyped-def]
        def tick(current, total, message):  # type: ignore[no-untyped-def]
            progress(current, total, message)
            if message.startswith("提交") and current == 1:
                raise KeyboardInterrupt  # 模拟 typer.echo 处到达的 SIGINT

        return real(plan, roots, report_name=report_name, progress=tick, cancel_check=cancel_check)

    monkeypatch.setattr(cli_export, "execute_export", interrupting)
    done = runner.invoke(app, args)
    assert done.exit_code == 1, done.output
    assert "已取消，已提交的副本保留" in done.output and "报告：" in done.output
    report = batch.out / REPORTS_DIR / DEFAULT_REPORT_NAME
    assert report.exists(), "中断后必须留下已提交清单"
    statuses = {name: row["status"] for name, row in _entries_of(report).items()}
    assert statuses == {
        "合同_V1.txt": "published",
        "独立.txt": "unprocessed",
        "合同_V2.txt": "skip",
        "补充协议.txt": "skip",
        "'note.txt": "skip",
    }
    assert [p.name for p in (batch.out / PUBLISH_DIR).rglob("*.txt")] == ["合同_V1.txt"]
    monkeypatch.undo()
    rerun = runner.invoke(app, args)
    assert rerun.exit_code == 0, rerun.output
    assert sorted(p.name for p in (batch.out / PUBLISH_DIR).rglob("*.txt")) == [
        "合同_V1.txt",
        "独立.txt",
    ]


# ------------------------------------------------------------------ 人工复核元数据


def test_manual_review_change_refuses_to_reuse_report(
    batch: SimpleNamespace, tmp_path: Path
) -> None:
    """首次导出后修改签章/审批/有效性：文件仍是 exists_same，但旧报告遗漏最新结论，
    必须拒绝沿用并要求新批次；相同结论的重跑才沿用。"""
    source, pending = SourceRef("r", "独立.txt"), SourceRef("r", "'note.txt")
    decisions = _decide(batch.report, {"独立.txt", "合同_V1.txt"})
    not_approved = replace(
        decisions,
        manual_reviews=(
            ManualReview(source, "present", "not_approved", "valid"),
            ManualReview(pending, "absent"),
        ),
    )
    result = execute_export(
        plan_export(batch.roots, batch.report, not_approved, batch.config, batch.out), batch.roots
    )
    assert _entries(result)["独立.txt"]["manual_review"]["approval"] == "not_approved"
    before = result.report.read_bytes() if result.report is not None else b""
    approved = replace(
        decisions,
        manual_reviews=(
            ManualReview(source, "present", "approved", "valid"),
            ManualReview(pending, "absent"),
        ),
    )
    plan = plan_export(batch.roots, batch.report, approved, batch.config, batch.out)
    assert next(i for i in plan.items if i.source == source).status == "exists_same"
    with pytest.raises(
        ValueError,
        match="人工复核结论已变化.*r:独立.txt.*approval=not_approved.*approval=approved.*新批次",
    ):
        execute_export(plan, batch.roots)
    # 只在报告里出现的待定成员：复核结论变化同样不能沿用旧报告。
    member = replace(
        decisions,
        manual_reviews=(
            ManualReview(source, "present", "not_approved", "valid"),
            ManualReview(pending, "present"),
        ),
    )
    with pytest.raises(ValueError, match="人工复核结论已变化.*r:'note.txt"):
        execute_export(
            plan_export(batch.roots, batch.report, member, batch.config, batch.out), batch.roots
        )
    # 未选成员被拆成独立待定组：没有新增也没有新冲突，但分组已与旧报告不同。
    v1, v2 = SourceRef("r", "合同_V1.txt"), SourceRef("r", "合同_V2.txt")
    split = replace(
        not_approved,
        groups=(
            DecisionGroup((v1,), "reviewed", v1),
            DecisionGroup((v2,)),
            *(g for g in decisions.groups if not {v1, v2} & set(g.members)),
        ),
    )
    plan = plan_export(batch.roots, batch.report, split, batch.config, batch.out)
    assert {i.status for i in plan.items} == {"exists_same", "skip"}
    with pytest.raises(
        ValueError, match="人工分组已变化.*r:合同_V1.txt.*当前为 reviewed（已选，1 个成员）"
    ):
        execute_export(plan, batch.roots)
    assert result.report is not None and result.report.read_bytes() == before
    assert [p.name for p in (batch.out / REPORTS_DIR).iterdir()] == [DEFAULT_REPORT_NAME]
    same = execute_export(
        plan_export(batch.roots, batch.report, not_approved, batch.config, batch.out), batch.roots
    )
    assert same.report_reused and same.report == result.report
    fresh = execute_export(
        plan_export(batch.roots, batch.report, approved, batch.config, tmp_path / "fresh"),
        batch.roots,
    )
    assert _entries(fresh)["独立.txt"]["manual_review"] == {
        "signature": "present",
        "approval": "approved",
        "validity": "valid",
    }


def test_source_set_or_pending_fingerprint_change_refuses_to_reuse_report(
    batch: SimpleNamespace,
) -> None:
    """多了一个待定项、少了一个待定项或待定项内容变化：旧报告条目数/指纹不同，
    不能作为同批次沿用。"""
    decisions = _decide(batch.report, {"独立.txt"})
    first = execute_export(
        plan_export(batch.roots, batch.report, decisions, batch.config, batch.out), batch.roots
    )
    before = first.report.read_bytes() if first.report is not None else b""
    # 重新扫描后绑定已变，决定须按新报告重建；新文件按草稿落在自己的待定组。
    added = SourceRef("r", "新增.txt")
    (batch.src / added.relative_path).write_text("新加入的独立材料。", encoding="utf-8")
    report = ReviewSession().build(batch.roots)
    plan = plan_export(batch.roots, report, _decide(report, {"独立.txt"}), batch.config, batch.out)
    assert plan.count("exists_same", "skip") == len(plan.items)  # 没有新增或新冲突
    with pytest.raises(
        ValueError, match="来源集合已变化：当前计划新增 1 个、缺少 0 个.*r:新增.txt"
    ):
        execute_export(plan, batch.roots)
    (batch.src / added.relative_path).unlink()
    note = SourceRef("r", "'note.txt")
    (batch.src / note.relative_path).write_text("待定成员的内容在导出后改变了。", encoding="utf-8")
    report = ReviewSession().build(batch.roots)
    plan = plan_export(batch.roots, report, _decide(report, {"独立.txt"}), batch.config, batch.out)
    with pytest.raises(ValueError, match="r:'note\\.txt 的指纹与旧报告不同"):
        execute_export(plan, batch.roots)
    (batch.src / note.relative_path).unlink()
    report = ReviewSession().build(batch.roots)
    plan = plan_export(batch.roots, report, _decide(report, {"独立.txt"}), batch.config, batch.out)
    with pytest.raises(
        ValueError, match="来源集合已变化：当前计划新增 0 个、缺少 1 个.*r:'note.txt"
    ):
        execute_export(plan, batch.roots)
    assert first.report is not None and first.report.read_bytes() == before
    assert [p.name for p in (batch.out / REPORTS_DIR).iterdir()] == [DEFAULT_REPORT_NAME]


def test_reused_report_must_fully_represent_current_result(batch: SimpleNamespace) -> None:
    """首次取消留下不完整的 export.jsonl，补完写入带时间戳的完整清单：再次重跑须返回
    能完整代表当前结果的清单；完整清单缺失的纯重跑则补写新清单，且不新增副本。"""
    decisions = _decide(batch.report, {"合同_V1.txt", "独立.txt"}, {"补充协议.txt"})
    plan = plan_export(batch.roots, batch.report, decisions, batch.config, batch.out)

    def cancel_after_first_commit(current: int, total: int, message: str) -> None:
        if message.startswith("提交") and current == 1:
            batch.cancel = True

    batch.cancel = False
    first = execute_export(
        plan, batch.roots, progress=cancel_after_first_commit, cancel_check=lambda: batch.cancel
    )
    assert first.cancelled and first.report is not None
    second = execute_export(plan, batch.roots)
    assert not second.cancelled and second.report is not None and second.report != first.report
    published = {p.relative_to(batch.out) for p in (batch.out / PUBLISH_DIR).rglob("*.txt")}

    def summary_of(path: Path) -> dict[str, object]:
        rows = [json.loads(line) for line in path.read_text("utf-8").splitlines()]
        return cast("dict[str, object]", rows[-1])

    third = execute_export(plan, batch.roots)
    assert third.report_reused and not third.cancelled and third.report == second.report
    assert summary_of(third.report)["cancelled"] is False
    assert "unprocessed" not in {row["status"] for row in _entries(third).values()}
    # 完整清单被移走后纯重跑：不完整清单不能冒充本次结果，补写新的完整清单。
    second.report.unlink()
    fourth = execute_export(plan, batch.roots)
    assert not fourth.report_reused and fourth.report is not None and fourth.report != first.report
    assert summary_of(fourth.report)["cancelled"] is False
    assert {p.relative_to(batch.out) for p in (batch.out / PUBLISH_DIR).rglob("*.txt")} == published
    fifth = execute_export(plan, batch.roots)
    assert fifth.report_reused and fifth.report == fourth.report


def test_scan_failure_blocks_plan_instead_of_exporting_partial_batch(
    batch: SimpleNamespace, tmp_path: Path
) -> None:
    """一个来源根不可访问：扫描失败不是常规排除，预览与执行都在 plan_export 拦下并指出
    来源与原因，CLI 非零退出，不把不完整批次当成功交付。"""
    roots = RootMap({**batch.roots.paths, "gone": tmp_path / "missing"})
    report = ReviewSession().build(roots)
    assert report.scan_summary.failed == 1
    assert len(report.documents) == len(batch.report.documents)
    decisions = _decide(report, {"合同_V1.txt", "独立.txt"})
    with pytest.raises(ValueError, match="来源扫描失败 1 处.*gone:\\. .*stat_failed：无法访问路径"):
        plan_export(roots, report, decisions, batch.config, batch.out)
    assert ReviewSession().build(batch.roots).scan_summary.failed == 0  # 常规排除不算失败
    decisions_path = tmp_path / "decisions.json"
    write_decisions(decisions_path, report, decisions)
    done = CliRunner().invoke(
        app,
        [
            "document-batch",
            "--root",
            f"r={batch.src}",
            "--root",
            f"gone={tmp_path / 'missing'}",
            "--review",
            "--decisions",
            str(decisions_path),
            "--export-dir",
            str(batch.out),
            "--yes",
        ],
    )
    assert done.exit_code == 1, done.output
    assert "错误: 来源扫描失败 1 处" in done.output and "gone" in done.output
    assert not batch.out.exists()


def test_report_escapes_unencodable_file_names(batch: SimpleNamespace) -> None:
    """文件名含非 UTF-8 字节（POSIX surrogateescape；Windows 上为未配对代理项）：提交后
    报告不能因严格 UTF-8 写入失败而丢失，读回时名字原样保留。"""
    odd = "\udcff.txt"
    (batch.src / odd).write_text("文件名含不可编码字符的独立材料。", encoding="utf-8")
    report = ReviewSession().build(batch.roots)
    decisions = _decide(report, {"合同_V1.txt", "独立.txt", odd})
    plan = plan_export(batch.roots, report, decisions, batch.config, batch.out)
    result = execute_export(plan, batch.roots)
    assert result.count("published") == 3 and not result.failed
    assert _entries(result)[odd]["status"] == "published"
    assert (batch.out / PUBLISH_DIR / "未分类" / odd).exists()
    assert execute_export(plan, batch.roots).report_reused  # 读回后与当前来源仍一致


# ------------------------------------------------------------------ 路径与分类


def test_manual_category_routes_target(batch: SimpleNamespace) -> None:
    source = next(
        s
        for s in (doc.scan.source for doc in batch.report.documents)
        if s.relative_path == "独立.txt"
    )
    config = ExportConfig(manual={source: "人工指定"})
    plan = plan_export(
        batch.roots, batch.report, _decide(batch.report, {"独立.txt"}), config, batch.out
    )
    item = next(item for item in plan.items if item.source == source)
    assert (
        item.target == f"{PUBLISH_DIR}/人工指定/独立.txt" and item.reason_code == "manual_category"
    )
    with pytest.raises(ValueError, match="人工分类引用了当前扫描中不存在的来源"):
        plan_export(
            batch.roots,
            batch.report,
            _decide(batch.report, {"独立.txt"}),
            ExportConfig(manual={SourceRef("r", "nope.txt"): "x"}),
            batch.out,
        )
