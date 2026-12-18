"""#193 页面接入：把显式选中的两行 A → B 交给关系对话框，并把确认后的动作落实为人工决定。

- 只处理用户明确选中的 A 与 B（第一行 A=before，第二行 B=after；可跨组，可原来同组）。
- 没有现成比较时调用既有按需比较（后台 job，可取消）；交换 A/B 即按 B → A 重新比较。
- 对话框非模态：动作与跳转始终绑定到对话框实际展示并已本地复核的那一对；比较在途、
  主页面忙闲变化、人工决定变化、重扫或关闭主页面时，旧对话框不得把决定作用到别的对上。
- 发送前、模型返回后与采纳前都按 #192 的文件状态快照（大小/修改时间/普通文件）核对 A、B：
  只 lstat，不重复计算 hash；文件被改动则不发送、不采纳。最终导出仍由既有校验负责。
- 采纳只记录本地复核通过的模型建议（依据只含本地事实与证据编号，不落盘模型自由文本）；
  拆组只动 A、B；保留全部等价于为两个单件组明确指定代表；其余成员、人工复核与关系记录
  保持不变；若原组其余成员会失去已指定的检索代表，必须再次显式确认，绝不静默丢失。
- 对话框线程先经 TaskLifecycle 登记再 start；宿主忙时对话框不启动线程。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QMessageBox

from file_toolbox.core.document_ai import ServiceConfig, environment_credential
from file_toolbox.core.document_batch import Comparison, SourceRef
from file_toolbox.core.document_batch.relations import input_guard
from file_toolbox.core.document_batch.relations_decisions import (
    PairRelation,
    RelationDecisionError,
    apply_plan,
    from_model_result,
    group_of,
    plan_choice,
)
from file_toolbox.core.document_batch.relations_result import RelationResult
from file_toolbox.gui.dialogs.document_batch_relations import (
    RelationAction,
    RelationDialog,
    RelationWorker,
)
from file_toolbox.gui.workers.document_batch_worker import relation_compare_job

if TYPE_CHECKING:
    from file_toolbox.core.document_batch import ReviewDecisions, ReviewReport, RootMap
    from file_toolbox.gui.dialogs.document_batch_tab import DocumentBatchTab

COMPARE_KIND = "relation_compare"
_KIND_LABELS = {
    "adopt": "采纳模型建议",
    "rejudge": "人工改判",
    "split": "拆组",
    "keep_all": "保留全部",
}
_STATE_LABELS = {"pending": "待定", "reviewed": "已审阅", "supplement": "补充协议"}


def _find(report: ReviewReport, before: SourceRef, after: SourceRef) -> Comparison | None:
    """只复用方向完全一致的现成比较；反向不等于正向，须重新按需比较。"""
    return next(
        (
            comparison
            for comparison in report.comparisons
            if comparison.before == before and comparison.after == after
        ),
        None,
    )


def _verifiable(report: ReviewReport) -> frozenset[SourceRef]:
    """与决定校验同一口径：有扫描指纹且读取未出问题的来源才能标为已审阅/指定代表。"""
    return frozenset(
        doc.scan.source
        for doc in report.documents
        if doc.scan.sha256 is not None
        and not {"input_changed", "read_failed"}.intersection(doc.extraction.issues)
    )


def _facts(
    report: ReviewReport, decisions: ReviewDecisions, before: SourceRef, after: SourceRef
) -> tuple[str, ...]:
    """可发给模型的确定性事实：#188 文件名补充提示与两侧所在人工组状态（不含正文）。

    只有肯定的补充线索才含“补充”二字：本地复核按该词判定“主件与补充”是否有支持。
    """
    hints = {doc.scan.source for doc in report.documents if doc.supplement_hint}
    facts: list[str] = []
    for label, source in (("A", before), ("B", after)):
        if source in hints:
            facts.append(f"{label} 文件名提示可能为补充协议（仅供人工参考）")
        group = group_of(decisions, source)
        if group is not None:
            facts.append(f"{label} 所在人工组状态：{_STATE_LABELS[group.state]}")
    same = group_of(decisions, before)
    if same is not None and same is group_of(decisions, after):
        facts.append("A 与 B 当前在同一人工组")
    return tuple(facts)


class RelationsCoordinator(QObject):
    """页面与关系对话框之间的薄适配；不持有决定，所有写入都经页面既有校验。"""

    def __init__(self, tab: DocumentBatchTab) -> None:
        super().__init__(tab)
        self._tab = tab
        self._pending_pair: tuple[SourceRef, SourceRef] | None = None  # 在途按需比较的目标对
        self._shown: Comparison | None = None  # 对话框当前展示（已本地复核）的这一对
        self._dialog: RelationDialog | None = None

    # ------------------------------------------------------------------ 打开
    def open(self) -> None:
        tab = self._tab
        current = tab._require_review()
        if current is None:
            return
        review, decisions = current
        sources = tab._selected()
        if len(sources) != 2:
            # _selected() 按表中行序返回：A/B 由上下位置决定，与点选先后无关。
            QMessageBox.warning(
                tab,
                "候选关系",
                "请在材料表中选择恰好两行：靠上者为 A（before），靠下者为 B（after）；"
                "可跨组选择，打开后可交换方向。",
            )
            return
        before, after = sources
        if group_of(decisions, before) is None or group_of(decisions, after) is None:
            QMessageBox.warning(tab, "候选关系", "所选文件不在当前人工决定中，请刷新后重试。")
            return
        self._compare(before, after, review.roots, review.report)

    def _compare(
        self, before: SourceRef, after: SourceRef, roots: RootMap, report: ReviewReport
    ) -> None:
        existing = _find(report, before, after)
        if existing is not None:
            self._show(existing)
            return
        # 扫描时没有这一方向的比较：按需重新读取字节比较（跨组、扫描件也适用）。
        self._pending_pair = (before, after)
        self._tab._start(
            COMPARE_KIND,
            self._tab._input_revision,
            f"按需比较 {before.relative_path} → {after.relative_path}",
            relation_compare_job(roots, report, before, after),
        )

    def compared(self, result: object, revision: int, sender: QObject | None) -> bool:
        """按需比较完成（由页面槽以 self.sender() 转入）：输入未变且与在途目标对一致才打开对话框。"""
        tab = self._tab
        pair, self._pending_pair = self._pending_pair, None
        if (
            tab._pending is None
            or tab._pending[0] != COMPARE_KIND
            or revision != tab._input_revision
        ):
            tab._task.report_result(sender, "输入已变更，未使用本次按需比较结果。", success=False)
            return True
        if not isinstance(result, Comparison) or pair is None:
            tab._task.report_result(sender, "按需比较结果与任务类型不符", success=False)
            return True
        if (result.before, result.after) != pair:
            tab._task.report_result(sender, "按需比较的来源与所选 A/B 不符", success=False)
            tab.lbl_status.setText("按需比较的来源与所选 A/B 不符，未打开对话框。")
            return True
        self._show(result)
        tab._task.report_result(
            sender, f"按需比较完成：{pair[0].relative_path} → {pair[1].relative_path}"
        )
        return True

    def _service(self) -> ServiceConfig:
        return self._tab._service() or ServiceConfig()

    def _show(self, comparison: Comparison) -> None:
        tab = self._tab
        # 不走 _require_review()：按需比较完成时页面仍在忙态收尾，那会误弹“请先扫描并审阅”。
        # 这里只认页面当前的扫描与决定；任一缺失就停止，不弹框，也不展示没有绑定的新对。
        review, decisions = tab._review, tab._decisions
        if review is None or decisions is None:
            self._shown = None
            tab.lbl_status.setText("扫描或人工决定已失效，未打开候选关系对话框；请重新扫描。")
            return
        dialog = self._dialog
        if dialog is None:
            dialog = RelationDialog(
                None,
                self._service(),
                credential_resolver=tab._ai_credential or environment_credential,
                service_provider=self._service,  # 设置里禁用后对话框不得再发请求
                parent=tab,
            )
            self._dialog = dialog
            dialog.set_tracker(self._tracked, self._cancel_tracked)
            dialog.action_decided.connect(self._decided)
            dialog.jump_requested.connect(self._jump)
            dialog.swap_requested.connect(self._swap)
            dialog.analyzed.connect(lambda _result: self._report("候选关系分析完成"))
            dialog.analysis_failed.connect(lambda text: self._report(text, success=False))
            dialog.analysis_cancelled.connect(self._cancelled)
        self._shown = comparison
        dialog.set_config(self._service())
        dialog.set_host_busy(tab._task.busy)  # 忙态收尾中先锁定，页面 _sync_actions 随后解锁
        dialog.set_input_guard(
            input_guard(review.roots, review.report, comparison.before, comparison.after)
        )
        # 先事实后比较：下一请求与本地事实都对应这一对，不继承上一对（如交换方向后）的事实。
        dialog.set_extra_facts(
            _facts(review.report, decisions, comparison.before, comparison.after)
        )
        dialog.set_comparison(comparison, initial=not dialog.isVisible())
        dialog.set_decision_revision(tab._revision)
        dialog.setWindowTitle(
            f"候选关系 · A={comparison.before.relative_path} → B={comparison.after.relative_path}"
        )
        if not dialog.isVisible():
            dialog.show()  # 非模态：主页面可见；会改动决定的按钮在主页面忙时被锁定

    def show_batch_result(
        self, pair: tuple[SourceRef, SourceRef], result: RelationResult, service: ServiceConfig
    ) -> None:
        """批量对话框复核：只打开所选材料之间已有的本地候选对并载入结果，不发送、不自动采纳。

        只对当前这一对操作：先把它绑定到对话框与主页面快照，再由对话框按当前服务、输入与人工决定
        重建请求核对；服务配置已变或核对不过就不载入。"""
        tab = self._tab
        review = tab._review
        if review is None:
            tab.lbl_status.setText("扫描结果已失效，未打开候选关系；请重新扫描。")
            return
        if service != self._service():
            tab.lbl_status.setText("AI 服务配置在批量建议之后已变更：结果未载入，请重新请求。")
            return
        existing = _find(review.report, pair[0], pair[1])
        if existing is None:
            tab.lbl_status.setText("这一对已不在当前扫描的候选关系中，未打开；请重新准备批量预览。")
            return
        self._show(existing)
        if self._dialog is not None and not self._dialog.adopt_result(result):
            tab.lbl_status.setText("批量结果未载入：请在候选关系对话框里查看原因，必要时重新分析。")

    # ------------------------------------------------------------------ 动作
    def _displayed(self) -> tuple[RelationDialog, Comparison] | None:
        """动作只绑定到对话框实际展示、且主页面仍认可的这一对。"""
        dialog, shown = self._dialog, self._shown
        if dialog is None or shown is None or dialog.comparison is not shown:
            QMessageBox.warning(self._tab, "候选关系", "比较已变化，请重新打开候选关系后再操作。")
            return None
        return dialog, shown

    def _decided(self, action: RelationAction) -> None:
        tab = self._tab
        bound = self._displayed()
        current = tab._require_review()
        if bound is None or current is None:
            return
        dialog, shown = bound
        review, decisions = current
        before, after = shown.before, shown.after
        if group_of(decisions, before) is None or group_of(decisions, after) is None:
            QMessageBox.warning(
                tab, "候选关系无法应用", "A 或 B 已不在当前人工决定中，请重新打开。"
            )
            return
        try:
            if action.kind in ("adopt", "rejudge"):
                relation = self._relation(dialog, shown, action)
                plan = plan_choice(decisions, before, after, action.kind, relation)
            else:
                # 可核验口径在计划阶段就给出有针对的提示，而不是等到二次确认后才被校验拒绝。
                plan = plan_choice(
                    decisions, before, after, action.kind, verifiable=_verifiable(review.report)
                )
        except (RelationDecisionError, ValueError) as error:
            QMessageBox.warning(tab, "候选关系无法应用", str(error))
            tab.lbl_status.setText(
                f"未应用（{_KIND_LABELS.get(action.kind, action.kind)}）：{error}"
            )
            return
        text = "\n".join([plan.summary, *plan.changes, *plan.warnings])
        if plan.requires_confirmation:
            answer = QMessageBox.question(
                tab,
                "其他成员将失去检索代表",
                text + "\n\n仍要执行？（选择“否”不会改动任何决定，请先人工指定新代表）",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                tab.lbl_status.setText(
                    f"已取消（{_KIND_LABELS[action.kind]}）：请先为原组其余成员人工指定代表。"
                )
                return
        original = tab._decisions
        tab._decisions = apply_plan(plan, confirm=True).resulting
        if not tab._validate():
            tab._decisions = original
            tab.lbl_status.setText(f"未应用（{_KIND_LABELS[action.kind]}）：决定校验未通过。")
            return
        tab._changed()  # 推进决定版本：对话框经 decisions_changed 得知，迟到的模型结果作废
        tab._refresh_table()
        # 计划摘要本身以动作名开头（“拆组：…”），状态栏改用具体变更，避免“已拆组：拆组：…”。
        detail = " ".join(plan.changes) or plan.summary
        tab.lbl_status.setText(f"已{_KIND_LABELS[action.kind]}：{detail}")

    def _relation(
        self, dialog: RelationDialog, shown: Comparison, action: RelationAction
    ) -> PairRelation:
        """采纳只接受本地复核通过、且与对话框动作一致的模型结果；改判记录人工判断。"""
        before, after = shown.before, shown.after
        if action.kind == "rejudge":
            return PairRelation(before, after, action.relation or "", "manual", action.summary)
        result = dialog.model_result
        if result is None or result.request.comparison is not shown:
            raise RelationDecisionError("没有对应这一对候选的模型结果，请重新分析。")
        if (changed := input_guard(*self._roots_report(), before, after)()) is not None:
            raise RelationDecisionError(changed)
        relation = from_model_result(before, after, result)  # 再次核对 adoptable
        if (relation.relation, result.basis) != (action.relation, action.summary):
            raise RelationDecisionError("模型结果与已确认的建议不一致，请重新分析。")
        return relation

    def _roots_report(self) -> tuple[RootMap, ReviewReport]:
        review = self._tab._review
        if review is None:
            raise RelationDecisionError("扫描结果已失效，请重新扫描。")
        return review.roots, review.report

    def _swap(self) -> None:
        bound = self._displayed()
        review = self._tab._review
        if bound is None or review is None:
            return
        _, shown = bound
        # 旧对话框继续显示原对，但主页面随即进入忙态：其动作按钮被锁定，不会作用到新对上。
        self._compare(shown.after, shown.before, review.roots, review.report)

    # ------------------------------------------------------------------ 定位
    def _jump(self, index: int, side: str) -> None:
        """跳回原差异：只选中对话框当前展示的 A 或 B 那一行，绝不跳到其他文件。"""
        tab = self._tab
        bound = self._displayed()
        if bound is None:
            return
        dialog, shown = bound
        source = shown.before if side == "A" else shown.after
        row = next((r for r, s in tab._rows.items() if s == source), None)
        if row is None:
            return
        tab.table.clearSelection()
        tab.table.selectRow(row)
        tab._show_detail()
        change = next((c for c in dialog._local if c.index == index), None)
        if change is not None:
            before = change.before.text or "（锚点）"
            after = change.after.text or "（锚点）"
            tab.diff_view.setPlainText(
                f"候选关系片段 {index}（{side}）\n  A: {before[:160]!r}\n  B: {after[:160]!r}\n\n"
                + tab.diff_view.toPlainText()
            )
        tab.workspace.show_section(1)  # 窄窗自动切到“预览与差异”，差异立即可见
        tab.lbl_status.setText(
            f"已定位到 {side}：{source.root_id}:{source.relative_path} 的第 {index} 个片段"
        )

    # ------------------------------------------------------------------ 主页面事件
    def host_busy_changed(self, busy: bool) -> None:
        if self._dialog is not None:
            self._dialog.set_host_busy(busy)

    def decisions_changed(self, revision: int) -> None:
        """主页面任一人工决定变化：对话框已显示/在途的模型建议不再可采纳；本地事实随组状态同步。"""
        dialog, shown = self._dialog, self._shown
        if dialog is None:
            return
        dialog.set_decision_revision(revision)
        review, decisions = self._tab._review, self._tab._decisions
        if (
            shown is not None
            and dialog.comparison is shown
            and review is not None
            and decisions is not None
        ):
            dialog.set_extra_facts(_facts(review.report, decisions, shown.before, shown.after))

    def service_changed(self) -> None:
        """AI 配置变化（含禁用）：对话框立即同步；未启用时不能发起任何模型请求。"""
        if self._dialog is not None:
            self._dialog.set_config(self._service())

    def input_changed(self) -> None:
        """重扫/输入变化：在途比较作废，旧对话框关闭（取消分析；线程未结束则延迟关闭）。"""
        self._pending_pair = None
        self._shown = None
        if self._dialog is not None:
            self._dialog.set_input_guard(None)
            self._dialog.close()

    def close_dialog(self) -> None:
        self.input_changed()

    # ------------------------------------------------------------------ 生命周期
    def _cancel_tracked(self, worker: RelationWorker) -> bool:
        task = self._tab._task
        return task.worker is worker and task.cancel()

    def _tracked(self, worker: RelationWorker) -> bool:
        """对话框线程 start 之前登记到既有 TaskLifecycle；宿主正忙则拒绝，对话框不会启动它。"""
        tab = self._tab
        if tab._task.busy or self._dialog is None:
            return False
        worker.cancellation_requested.connect(self._dialog.mark_cancelling)
        tab._task.track(worker, "分析候选关系 A → B")
        worker.finished.connect(tab._on_worker_finished)
        tab._sync_actions()
        return True

    def _cancelled(self, worker: QObject | None) -> None:
        # 带线程身份：对话框取消、任务中心取消、关闭时取消都走取消口径，不记为失败。
        self._tab._task.report_result(worker, "已取消候选关系分析", cancelled=True)

    def _report(self, summary: str, *, success: bool = True) -> None:
        worker = self._dialog.worker if self._dialog is not None else None
        self._tab._task.report_result(worker, summary, success=success)


__all__ = ["COMPARE_KIND", "RelationsCoordinator"]
