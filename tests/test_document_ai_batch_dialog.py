"""#194 独立批量建议对话框：选择与预算一致、逐项状态、失败项重跑不丢旧结果、取消/Esc/关闭安全。"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QFileDialog, QWidget
from test_document_batch_ai_batch import _same_target
from test_document_batch_ai_cli import CONTRACT, FILES, _Server, _write

from file_toolbox.core.document_ai import BatchLimits, ServiceConfig, SuggestionCache
from file_toolbox.core.document_batch import (
    ExportConfig,
    FieldBatch,
    FieldBatchOutcome,
    FieldBatchResult,
    ReviewSession,
    RootMap,
    SourceRef,
    load_batch_suggestions,
    read_batch_statuses,
)
from file_toolbox.gui.dialogs.document_ai_batch_dialog import (
    DocumentAIBatchDialog,
    _outcome_report,
)
from file_toolbox.gui.task_lifecycle import TaskLifecycle, TaskOutcome, TaskSnapshot
from file_toolbox.gui.workers import document_ai_batch_worker
from file_toolbox.gui.workers.document_ai_batch_worker import (
    BatchItem,
    BatchMode,
    BatchPlan,
    batch_preview_job,
    batch_send_job,
    fields_plan,
    review_items,
)
from file_toolbox.gui.workers.document_batch_worker import DocumentBatchWorker

OTHER = SourceRef("r", "乙项目_2024_REF-222_V2.txt")


@pytest.fixture(scope="module")
def app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _requests_for(chosen: set[int]) -> int:
    return len(chosen)


PLAN = BatchPlan(
    BatchMode.FIELDS,
    (
        "批量建议：3 个文件（每个文件一个请求）",
        "并发上限 2，请求预算 3，重试至多 1 次",
        "建议缓存：已禁用",
    ),
    tuple(
        BatchItem(i, f"r:文件{i}.txt", f"r:文件{i}：标题", f'{{"item":{i}}}', (f"key{i}",))
        for i in range(3)
    ),
    tuple(SourceRef("r", f"文件{i}.txt") for i in range(3)),
    (("r:无字段.txt", "没有可请求的字段"),),
    2,
    3,
    1,
    0,
    _requests_for,
    object(),
)


def _wait(app: QApplication, condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()
    assert condition()


def _idle(dlg: DocumentAIBatchDialog) -> bool:
    return dlg._task.worker is None and dlg._pending is None


def _outcome(index: int, status: str, error: str = "") -> FieldBatchOutcome:
    return FieldBatchOutcome(
        SourceRef("r", f"文件{index}.txt"),
        status,
        0 if status == "skipped" else 1,
        error,
        False,
        None,
    )


def _result(statuses: dict[int, str]) -> FieldBatchResult:
    return FieldBatchResult(tuple(_outcome(i, statuses.get(i, "skipped")) for i in range(3)))


def _dialog(
    send_job: Callable[[BatchPlan, frozenset[int]], object], parent: QWidget | None = None
) -> DocumentAIBatchDialog:
    return DocumentAIBatchDialog(
        lambda: lambda c, p: PLAN,
        lambda plan, skip, cache: send_job(plan, skip),
        SuggestionCache(0),
        parent=parent,
    )


def test_summary_matches_selection_and_send_only_after_confirmation(app: QApplication) -> None:
    sent: list[frozenset[int]] = []

    def send_job(plan: BatchPlan, skip: frozenset[int]) -> Callable[..., FieldBatchResult]:
        sent.append(skip)
        return lambda cancel, progress: (
            _result({0: "success", 1: "success"}) if skip == frozenset({2}) else _result({})
        )

    dlg = _dialog(send_job)
    results: list[FieldBatchResult] = []
    dlg.batch_sent.connect(results.append)
    dlg.show()
    dlg.prepare()
    _wait(app, lambda: _idle(dlg))
    assert (
        "本次发送" not in dlg.header.toPlainText()
        and "不请求 r:无字段.txt" in dlg.header.toPlainText()
    )
    assert "本次发送 3/3 项，合并后 3 项，含重试最多 3 次请求" in dlg.summary.text()
    assert (
        dlg.btn_send.isEnabled() and not dlg.btn_review.isEnabled() and not dlg.btn_save.isEnabled()
    )
    dlg.items.item(2).setCheckState(Qt.CheckState.Unchecked)
    assert "本次发送 2/3 项，合并后 2 项，含重试最多 3 次请求" in dlg.summary.text()
    assert "3 项" not in dlg.header.toPlainText().split("\n")[0].replace("3 个文件", "")
    dlg.btn_send.click()
    assert sent == [frozenset({2})]
    assert not dlg.items.isEnabled() and not dlg.btn_send.isEnabled() and dlg.btn_cancel.isVisible()
    _wait(app, lambda: _idle(dlg))
    assert dlg.items.isEnabled() and dlg.progress.isHidden()
    assert dlg.items.item(0).text() == "[1] 成功 r:文件0.txt"  # 状态在长路径前
    assert dlg.items.item(0).toolTip() == "成功（请求 1 次）"
    assert dlg.items.item(2).text() == "[3] 待发送 r:文件2.txt"
    assert "本次完成：跳过 1, 成功 2" in dlg.status.text()
    assert (
        "已请求项：成功 2、命中 0、失败 0、取消 0" in dlg.summary.text()
        and "可以发送" not in dlg.summary.text()
    )
    assert len(results) == 1 and results[0].counts()["success"] == 2
    assert (
        dlg.btn_save.isEnabled() and dlg.btn_review.isEnabled() and not dlg.btn_failed.isEnabled()
    )
    dlg.btn_review.click()
    assert "还没有可复核的建议" in dlg.status.text()
    dlg.close()


def test_review_hands_over_merged_outcomes_and_refuses_without_authorization(
    app: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """分次发送的跨项同名校验只对合并后的整体结果生效：复核交出去的是 _merged() 标记后的建议，
    不是逐次留下的原结果；授权收回后发送/复核/保存即使被程序触发也一律拒绝。"""
    first, second, flagged = object(), object(), object()
    monkeypatch.setattr(
        document_ai_batch_worker, "flag_shared_targets", lambda sets: [flagged] * len(sets)
    )
    merged_plan = replace(PLAN, merge=document_ai_batch_worker.merge_field)
    sends = 0

    def send_job(plan: BatchPlan, skip: frozenset[int]) -> Callable[..., FieldBatchResult]:
        nonlocal sends
        sends += 1
        if sends == 1:
            return lambda cancel, progress: FieldBatchResult(
                (
                    replace(_outcome(0, "success"), suggestions=first),
                    _outcome(1, "skipped"),
                    _outcome(2, "skipped"),
                )
            )
        return lambda cancel, progress: FieldBatchResult(
            (
                _outcome(0, "skipped"),
                replace(_outcome(1, "success"), suggestions=second),
                _outcome(2, "skipped"),
            )
        )

    dlg = DocumentAIBatchDialog(
        lambda: lambda c, p: merged_plan,
        lambda plan, skip, cache: send_job(plan, skip),
        SuggestionCache(0),
    )
    reviewed: list[object] = []
    dlg.review_requested.connect(reviewed.append)
    dlg.show()
    dlg.prepare()
    _wait(app, lambda: _idle(dlg))
    dlg.items.item(1).setCheckState(Qt.CheckState.Unchecked)
    dlg.items.item(2).setCheckState(Qt.CheckState.Unchecked)
    dlg.btn_send.click()
    _wait(app, lambda: _idle(dlg))
    dlg.items.item(0).setCheckState(Qt.CheckState.Unchecked)
    dlg.items.item(1).setCheckState(Qt.CheckState.Checked)
    dlg.btn_send.click()
    _wait(app, lambda: _idle(dlg))
    assert [one.suggestions is flagged for one in dlg._merged().outcomes[:2]] == [True, True]
    assert dlg._outcomes[0].suggestions is first and dlg._outcomes[1].suggestions is second
    dlg.items.item(0).setCheckState(Qt.CheckState.Checked)
    dlg.btn_review.click()
    assert [(source, suggestion is flagged) for source, suggestion in reviewed[0]] == [
        (SourceRef("r", "文件0.txt"), True),
        (SourceRef("r", "文件1.txt"), True),
    ]
    dlg.invalidate("人工决定或输入已变更")
    dlg.btn_send.click()
    dlg.btn_review.click()
    assert len(reviewed) == 1 and dlg._task.worker is None
    dlg.close()


def test_failed_items_and_single_item_rerun_keep_other_results(app: QApplication) -> None:
    sent: list[frozenset[int]] = []

    def send_job(plan: BatchPlan, skip: frozenset[int]) -> Callable[..., FieldBatchResult]:
        sent.append(skip)
        statuses = (
            {0: "success", 1: "failed", 2: "success"}
            if len(sent) == 1
            else {i: "success" for i in range(3) if i not in skip}
        )
        return lambda cancel, progress: _result(statuses)

    dlg = _dialog(send_job)
    results: list[FieldBatchResult] = []
    dlg.batch_sent.connect(results.append)
    dlg.show()
    dlg.prepare()
    _wait(app, lambda: _idle(dlg))
    dlg.btn_send.click()
    _wait(app, lambda: _idle(dlg))
    assert "失败" in dlg.items.item(1).text() and dlg.btn_failed.isEnabled()
    assert "成功" in dlg.items.item(0).text() and "成功" in dlg.items.item(2).text()
    dlg.btn_failed.click()
    assert dlg._chosen() == frozenset({1}) and "本次发送 1/3 项" in dlg.summary.text()
    dlg.btn_send.click()
    _wait(app, lambda: _idle(dlg))
    assert sent == [frozenset(), frozenset({0, 2})]
    assert (
        all("成功" in dlg.items.item(i).text() for i in range(3)) and not dlg.btn_failed.isEnabled()
    )
    assert [o.status for o in results[-1].outcomes] == [
        "success",
        "success",
        "success",
    ]  # 旧结果未丢
    dlg.items.setCurrentRow(0)
    dlg.btn_one.click()
    assert dlg._chosen() == frozenset({0}) and "只重跑这一项" in dlg.status.text()
    dlg.close()


def test_cancel_esc_and_parent_close_are_safe(app: QApplication) -> None:
    def send_job(plan: BatchPlan, skip: frozenset[int]) -> Callable[..., FieldBatchResult]:
        def run(
            cancel: Callable[[], bool], progress: Callable[[int, int, str], None]
        ) -> FieldBatchResult:
            progress(1, 3, "已完成 1 项")
            while not cancel():
                time.sleep(0.01)
            return _result({0: "success", 1: "cancelled", 2: "cancelled"})

        return run

    parent = QWidget()
    parent.show()
    task = TaskLifecycle(parent)  # 与主页面共用句柄：任务中心、取消与关闭都走它
    snapshots: list[TaskSnapshot] = []
    task.observe_session("document-batch", snapshots.append)
    dlg = DocumentAIBatchDialog(
        lambda: lambda c, p: PLAN,
        lambda plan, skip, cache: send_job(plan, skip),
        SuggestionCache(0),
        parent=parent,
        lifecycle=task,
    )
    dlg.show()
    dlg.prepare()
    _wait(app, lambda: _idle(dlg))
    dlg.btn_send.click()
    _wait(app, lambda: dlg._task.worker is not None)
    dlg.reject()  # Esc：只请求取消，不关窗
    assert dlg.isVisible() and parent.isVisible()
    _wait(app, lambda: _idle(dlg))
    assert "已取消 2" in dlg.status.text() and "成功" in dlg.items.item(0).text()
    dlg.btn_send.click()
    _wait(app, lambda: dlg._task.worker is not None)
    dlg.close()  # 主页面关闭时先关对话框：自己的任务在跑 → 只请求取消，窗口先留着
    assert dlg.isVisible() and parent.isVisible()
    # 主窗口的关闭入口：封住新任务并等真实 finished，再重试关闭（对话框随后一起关闭）
    assert task.begin_owner_close(parent.close) is True
    assert dlg._task.closing and not dlg.btn_send.isEnabled()
    _wait(app, lambda: not parent.isVisible(), timeout=8.0)
    assert not dlg.isVisible()
    assert [s.operation for s in snapshots if s.finished] == [
        "准备批量建议预览",
        "发送批量建议（3 项）",
        "发送批量建议（3 项）",
    ]
    assert [s.outcome for s in snapshots if s.finished] == [
        TaskOutcome.SUCCEEDED,  # 预览准备成功
        TaskOutcome.CANCELLED,  # Esc 取消时保留首项成功，两项取消，没有失败项。
        TaskOutcome.CANCELLED,  # 随主窗口关闭取消：同上
    ]
    dlg.close()
    assert not dlg.isVisible()


def test_dialog_fits_150_percent_950x640_without_overlap(app: QApplication) -> None:
    dlg = _dialog(lambda p, s: lambda c, q: _result({}))
    dlg.show()
    dlg.prepare()
    _wait(app, lambda: _idle(dlg))
    dlg.resize(633, 427)  # 150% 缩放下 950×640 物理像素
    app.processEvents()
    assert dlg.width() <= 633 and dlg.height() <= 427, (dlg.width(), dlg.height())
    inside = dlg.rect()
    core = [
        dlg.header,
        dlg.summary,
        dlg.items,
        dlg.body,
        dlg.btn_failed,
        dlg.btn_review,
        dlg.btn_prepare,
        dlg.btn_save,
        dlg.btn_send,
        dlg.status,
    ]
    for widget in core:
        assert widget.isVisible(), widget
        assert inside.contains(widget.mapTo(dlg, widget.rect().topLeft())), widget
        assert inside.contains(widget.mapTo(dlg, widget.rect().bottomRight())), widget

    def bottom(widget: QWidget) -> int:
        return widget.mapTo(dlg, widget.rect().bottomRight()).y()

    def top(widget: QWidget) -> int:
        return widget.mapTo(dlg, widget.rect().topLeft()).y()

    assert bottom(dlg.header) <= top(dlg.summary) <= bottom(dlg.summary) <= top(dlg.items)
    assert bottom(dlg.items) <= top(dlg.status) <= bottom(dlg.status) <= top(dlg.btn_send)
    assert dlg.items.height() > 60 and dlg.header.height() > 40
    dlg.items.setCurrentRow(2)
    app.processEvents()
    assert dlg.body.toPlainText() == '{"item":2}' and dlg.body.height() > 60
    dlg.close()


def test_worker_jobs_prepare_async_and_send_per_file(tmp_path: Path, app: QApplication) -> None:
    src = tmp_path / "src"
    _write(src, FILES)
    server = _Server()
    roots = RootMap({"r": src})
    report = ReviewSession().build(roots)
    service = ServiceConfig(
        enabled=True,
        endpoint=server.url,
        model="fake-model",
        allow_plain_http=True,
        timeout_seconds=5.0,
    )
    try:
        worker = DocumentBatchWorker(
            batch_preview_job(
                roots,
                report,
                ExportConfig(),
                [CONTRACT, OTHER],
                "selected",
                service,
                BatchLimits(2, 4, 1),
                60,
            )
        )
        done: list[object] = []
        worker.finished_ok.connect(done.append)
        worker.start()
        _wait(app, lambda: not worker.isRunning())
        plan = done[0]
        assert isinstance(plan, BatchPlan) and plan.mode is BatchMode.FIELDS
        assert plan.items[0].label == f"r:{CONTRACT.relative_path}" and len(plan.items) == 2
        assert plan.items[0].body and not plan.items[0].scope.startswith("[")
        assert (plan.workers, plan.max_requests, plan.retries, plan.cache_seconds) == (2, 4, 1, 60)
        assert (
            plan.send_summary(frozenset({0}))
            == "本次发送 1/2 项，合并后 1 项，含重试最多 2 次请求；请求预算 4，并发上限 2，暂时性错误单项重试至多 1 次"
        )
        assert "本次发送" not in "\n".join(plan.header)
        # 不请求的文件只在 excluded 里给一次，表头里不再重复。
        assert isinstance(plan.payload, FieldBatch)
        raw = replace(plan.payload, excluded=((CONTRACT, "理由"),))
        assert any(line.startswith("  不请求") for line in raw.describe(bodies=False))
        with_excluded = fields_plan(raw)
        assert len(with_excluded.excluded) == 1 and "不请求" not in "\n".join(with_excluded.header)
        assert plan.items[0].key != plan.items[1].key
        assert [one.key for one in fields_plan(plan.payload).items] == [i.key for i in plan.items]
        assert (
            isinstance(plan.payload, FieldBatch) and fields_plan(plan.payload).items == plan.items
        )
        assert not server.requests
        sent = DocumentBatchWorker(
            batch_send_job(plan, SuggestionCache(60, tmp_path / "data"), skip=frozenset({1}))
        )
        results: list[object] = []
        sent.finished_ok.connect(results.append)
        sent.start()
        _wait(app, lambda: not sent.isRunning())
        result = results[0]
        assert isinstance(result, FieldBatchResult)
        assert [one.status for one in result.outcomes] == ["success", "skipped"]
        assert len(server.requests) == 1
        # 复核信号只带勾选且已有建议的项；第 2 项（跳过）不会带出。
        items = review_items(plan, result, frozenset({0, 1}))
        assert [one[0] for one in items] == [CONTRACT] and items[0][1].documents
    finally:
        server.close()


def test_gui_save_merge_rerun_and_replacement_with_real_files(
    tmp_path: Path, app: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """实测回归：第 3 项取消勾选后保存须按原计划顺序补 skipped；重读、拒绝覆盖、同名重校验、取代说明。"""
    third = SourceRef("r", "丙项目_2025_REF-333_V1.txt")
    src = tmp_path / "src"
    _write(
        src,
        {
            **FILES,
            OTHER.relative_path: "乙项目服务协议\n编号：REF-222\n采购部门\n",
            third.relative_path: "丙项目采购合同\n编号：REF-333\n",
        },
    )
    server = _Server(reply=_same_target)
    roots = RootMap({"r": src})
    report = ReviewSession().build(roots)
    service = ServiceConfig(
        enabled=True,
        endpoint=server.url,
        model="fake-model",
        allow_plain_http=True,
        timeout_seconds=5.0,
    )
    cache = SuggestionCache(0)
    sends: list[int] = []

    def send_job(plan: BatchPlan, skip: frozenset[int], cache: SuggestionCache) -> object:
        sends.append(1)
        if len(sends) == 2:  # 第二次：单项重跑（第 1 项）成功
            return batch_send_job(plan, cache, skip=skip)
        if len(sends) == 3:  # 第三次：已成功的第 1 项再次请求失败
            return lambda c, p: FieldBatchResult(
                (_outcome_src(plan.sources[0], "failed", "budget"),)
            )
        return batch_send_job(plan, cache, skip=skip)

    dlg = DocumentAIBatchDialog(
        lambda: batch_preview_job(
            roots,
            report,
            ExportConfig(),
            [CONTRACT, OTHER, third],
            "selected",
            service,
            BatchLimits(2, 4, 1),
        ),
        send_job,
        cache,
    )
    dlg.show()
    dlg.prepare()
    _wait(app, lambda: _idle(dlg))
    assert dlg.items.count() == 3
    dlg.items.item(2).setCheckState(Qt.CheckState.Unchecked)
    dlg.btn_send.click()
    _wait(app, lambda: _idle(dlg))
    merged = dlg._merged()
    assert [one.status for one in merged.outcomes] == ["success", "success", "skipped"]
    out = tmp_path / "result.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(out), "JSON (*.json)"))
    dlg.btn_save.click()
    assert out.exists() and "敏感内容" in dlg.status.text()
    statuses = read_batch_statuses(out)
    assert list(statuses) == [CONTRACT, OTHER, third]
    assert [statuses[one] for one in (CONTRACT, OTHER, third)] == ["success", "success", "skipped"]
    loaded = load_batch_suggestions(out, report, ExportConfig())
    assert [source for source, _ in loaded] == [CONTRACT, OTHER]
    assert all(one_set.documents[0].field("target_dir").state == "valid" for _, one_set in loaded)
    before = out.read_bytes()
    dlg.btn_save.click()  # 同一路径：不覆盖
    assert "结果未保存" in dlg.status.text() and out.read_bytes() == before
    dlg.items.setCurrentRow(0)
    dlg.btn_one.click()  # 只选当前项（第 1 行）重跑
    assert dlg._chosen() == frozenset({0})
    dlg.btn_send.click()
    _wait(app, lambda: _idle(dlg))
    assert "未重跑的 1 项保留原状态" in dlg.status.text()  # 只有第 2 项有旧结果；第 3 项从未请求
    # 跨项同名校验必须对合并后的全部建议重做，而不是沿用单次结果：用探针核对参与校验的集合。
    seen_sets: list[int] = []
    real_flag = document_ai_batch_worker.flag_shared_targets
    monkeypatch.setattr(
        document_ai_batch_worker,
        "flag_shared_targets",
        lambda sets: (seen_sets.append(len(sets)), real_flag(sets))[1],
    )
    assert [one.status for one in dlg._merged().outcomes] == ["success", "success", "skipped"]
    items = review_items(dlg._plan, dlg._merged(), frozenset({0, 1}))
    assert len(items) == 2 and seen_sets == [2, 2]  # 第 1、2 项都参与；跳过的第 3 项不参与
    dlg.btn_send.click()  # 第三次：第 1 项失败，取代之前的成功
    _wait(app, lambda: _idle(dlg))
    assert "第 1 项本次未成功，已取代之前的成功状态" in dlg.status.text()
    assert (
        dlg._merged().outcomes[0].status == "failed"
        and dlg._merged().outcomes[1].status == "success"
    )
    dlg.close()
    server.close()


def _outcome_src(source: SourceRef, status: str, error: str = "") -> FieldBatchOutcome:
    return FieldBatchOutcome(source, status, 1, error, False, None)


def test_gui_reprepare_remaps_by_source_and_revokes_old_authorization(
    app: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重新准备后来源顺序变化：结果按来源+一致性键重映射；准备失败/取消/过期时旧授权收回。"""
    dlg = _dialog(lambda plan, skip: lambda c, p: _result({0: "success", 1: "success"}))
    dlg.show()
    dlg.prepare()
    _wait(app, lambda: _idle(dlg))
    dlg.btn_send.click()
    _wait(app, lambda: _idle(dlg))
    assert [one.status for one in dlg._merged().outcomes] == ["success", "success", "skipped"]
    assert dlg.btn_save.isEnabled() and dlg.btn_review.isEnabled()
    # 新预览：顺序颠倒，且“文件0”的请求内容变了（键不同）→ 其旧结果不复用。
    reordered = replace(
        PLAN,
        items=(PLAN.items[2], replace(PLAN.items[0], key=("changed",)), PLAN.items[1]),
        sources=(PLAN.sources[2], PLAN.sources[0], PLAN.sources[1]),
    )
    dlg._show_plan(reordered)
    assert sorted(dlg._outcomes) == [2] and dlg._merged().outcomes[2].source == PLAN.sources[1]
    assert dlg.items.item(2).text().startswith("[3] 成功") and dlg.items.item(0).text().startswith(
        "[1] 待发送"
    )

    # 准备失败：旧授权收回，发送/复核/保存停用
    def failing(cancel_check: object, progress: object) -> object:
        raise ValueError("读取失败")

    dlg._plan_job = lambda: failing
    dlg.prepare()
    assert not dlg._authorized and not dlg.btn_send.isEnabled()  # 准备一开始就收回旧预览的授权
    _wait(app, lambda: _idle(dlg))
    assert "失败" in dlg.status.text() and not dlg.btn_review.isEnabled()
    assert not dlg.btn_send.isEnabled() and not dlg.btn_save.isEnabled()
    # 准备被取消：同样停用
    dlg._plan_job = lambda: lambda cancel_check, progress: None
    dlg.prepare()
    _wait(app, lambda: _idle(dlg))
    assert "已取消准备" in dlg.status.text() and not dlg.btn_send.isEnabled()
    # 真实结果上报：取消/失败/部分失败/过期都不记“已完成”
    assert _outcome_report("plan", PLAN)[1] == {}
    assert _outcome_report("plan", None) == ("已取消准备批量预览", {"cancelled": True})
    ok = _outcome_report("send", _result({0: "success", 1: "hit"}))
    assert ok[1] == {} and "成功 1、命中 1" in ok[0]
    part = _outcome_report("send", _result({0: "success", 1: "failed"}))
    assert part[1] == {"partial": True}
    assert _outcome_report("send", _result({0: "failed"}))[1] == {"success": False}
    assert _outcome_report("send", _result({0: "cancelled"}))[1] == {"cancelled": True}
    mixed = _result({0: "success", 1: "cancelled", 2: "cancelled"})
    assert _outcome_report("send", mixed)[1] == {"cancelled": True}
    stale = FieldBatchResult((_outcome_src(PLAN.sources[0], "failed", "stale"),))
    assert _outcome_report("send", stale)[1] == {"success": False}
    assert _outcome_report("send", stale)[0].endswith("输入已变更，本次响应作废")
    assert _outcome_report("send", None)[1] == {"cancelled": True}
    dlg.close()
