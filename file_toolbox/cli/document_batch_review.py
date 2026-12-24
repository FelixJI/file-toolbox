"""Explicit offline review CLI; terminal output is metadata only."""

import json
from collections import Counter
from dataclasses import replace
from pathlib import Path

import typer

from file_toolbox.core.document_batch import (
    NamingRules,
    ReviewReport,
    ReviewSession,
    RootMap,
    SourceRef,
    draft_decisions,
    load_decisions,
    write_decisions,
    write_review,
)
from file_toolbox.core.document_batch.decisions import check_new_json
from file_toolbox.core.document_batch.resume import ResumePlan, resume_decisions


def visible_json(value: object) -> str:
    """Keep readable Unicode but escape controls, bidi overrides and surrogate paths."""
    encoded = json.dumps(value, ensure_ascii=False)
    return "".join(
        char if char.isprintable() else json.dumps(char, ensure_ascii=True)[1:-1]
        for char in encoded
    )


def _sources(references: list[str]) -> tuple[SourceRef, SourceRef]:
    if len(references) != 2:
        raise ValueError("--compare 须按 A→B 顺序传入两次 ROOT_ID:相对路径")
    sources = []
    for ref in references:
        root_id, delimiter, relative = ref.partition(":")
        if not delimiter or not relative:
            raise ValueError("--compare 须为 ROOT_ID:相对路径")
        sources.append(SourceRef(root_id, relative))
    return sources[0], sources[1]


def _summary(report: ReviewReport) -> None:
    by_kind = Counter(group.kind for group in report.groups)
    comparisons = Counter(comparison.kind for comparison in report.comparisons)
    issues = Counter(issue for doc in report.documents for issue in doc.extraction.issues)
    review = sum(doc.extraction.status != "complete" for doc in report.documents)
    typer.echo(
        f"材料 {len(report.documents)}，待人工复核提取 {review}，扫描失败 {report.scan_summary.failed}；"
        f"同字节组 {by_kind['byte_identical']}，规范文本相同组 {by_kind['normalized_text_identical']}，"
        f"同名冲突组 {by_kind['same_name_conflict']}，近似修订对 {comparisons['near_revision']}"
    )
    typer.echo(
        f"候选比较 {report.stats.candidate_pairs} 对；跳过高频键 {report.stats.common_keys_skipped}，"
        f"每源候选上限触达 {int(report.stats.pair_limit_reached)}，"
        f"批量提取预算延后 {report.stats.text_budget_deferred}，"
        f"报告预算省略片段 {report.stats.fragments_omitted_by_report_limit}"
    )
    if issues:
        typer.echo(
            "提取原因: " + ", ".join(f"{code}={count}" for code, count in sorted(issues.items()))
        )
    pair = report.requested_comparison
    if pair is not None:
        a = visible_json(pair.before.relative_path)
        b = visible_json(pair.after.relative_path)
        typer.echo(
            f"显式 A/B: {pair.before.root_id}:{a} → {pair.after.root_id}:{b}，差异 {len(pair.fragments)} 段"
        )
        for fragment in pair.fragments:
            a_position = (
                fragment.before.start.location if fragment.before.start is not None else "—"
            )
            b_position = fragment.after.start.location if fragment.after.start is not None else "—"
            typer.echo(f"  {a_position} → {b_position}")
        if pair.issues:
            typer.echo("比较提示: " + ", ".join(pair.issues))
        for side, coverage in (("A", pair.before_coverage), ("B", pair.after_coverage)):
            if coverage is not None and coverage.issues:
                typer.echo(f"{side} 提取提示: " + ", ".join(coverage.issues))


def _resume_summary(plan: ResumePlan) -> None:
    representatives = sum(
        group.state == "reviewed" and group.representative is not None
        for group in plan.decisions.groups
    )
    supplements = sum(group.state == "supplement" for group in plan.decisions.groups)
    typer.echo(
        f"续审草稿：保留原分组 {plan.retained_groups} 组，其中已选代表 {representatives} 组，"
        f"另有独立保留的补充协议 {supplements} 组；"
        f"当前共 {plan.pending_groups} 组待定，撤下人工确认 {plan.cleared_reviews} 条"
    )
    for change in plan.changes:
        ref = change.source
        typer.echo(f"  {ref.root_id}:{visible_json(ref.relative_path)}  {change.reason}")
    for old, new in plan.weak_matches:
        typer.echo(
            f"  仅文本线索，保留原选择，建议核对：{old.root_id}:{visible_json(old.relative_path)}"
            f" ↔ {new.root_id}:{visible_json(new.relative_path)}"
        )
    typer.echo("仅按本次扫描发现的候选判断关联。请复核待定组后另行导出。")


def run_review(
    roots: RootMap,
    *,
    rules: NamingRules | None,
    exclude: list[Path],
    output: Path | None,
    decision_output: Path | None,
    decision_input: Path | None,
    resume_input: Path | None = None,
    requested: list[str],
    yes: bool,
) -> None:
    if output is not None and decision_output is not None:
        raise ValueError("报告和人工决定请分次写入；只指定一种输出路径")
    if yes and output is None and decision_output is None:
        raise ValueError("审阅 --yes 须同时指定 --output 或 --decision-output")
    if resume_input is not None and decision_output is not None:
        check_new_json(decision_output)
    pair = _sources(requested) if requested else None
    session = ReviewSession()
    report = session.build(roots, rules=rules, exclude=exclude)
    if pair is not None:
        report = replace(report, requested_comparison=session.compare_sources(roots, report, *pair))
    decisions = load_decisions(decision_input, report) if decision_input is not None else None
    if resume_input is not None:
        plan = resume_decisions(resume_input, report)
        _resume_summary(plan)
        decisions = plan.decisions
    elif decisions is not None:
        typer.echo(
            f"人工决定已校验：{len(decisions.groups)} 组，{len(decisions.manual_reviews)} 条人工确认"
        )
    if yes and output is not None:
        write_review(output, report)
        typer.echo("已写入审阅报告（包含原文片段，不覆盖已有文件）")
    elif yes and decision_output is not None:
        write_decisions(decision_output, report, decisions or draft_decisions(report))
        typer.echo("已写入人工决定（不覆盖已有文件）")
    else:
        typer.echo("审阅预览（只读；终端不显示正文）")
    _summary(report)
    if report.scan_summary.failed or any(
        {"input_changed", "read_failed"}.intersection(doc.extraction.issues)
        for doc in report.documents
    ):
        raise typer.Exit(1)
