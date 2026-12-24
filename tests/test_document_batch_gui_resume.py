"""#236 续审（桌面）：补件或改动材料后，按当前扫描预览旧人工决定能保留多少；确认只更新内存草稿。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from document_batch_gui_helpers import (
    FakePreview,
    extracted,
    install_fake_preview,
    make_tab,
    quiet_boxes,
    row_of,
    scan,
    settle,
)
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox
from typer.testing import CliRunner

from file_toolbox.cli.main import app as cli_app
from file_toolbox.core.document_batch import (
    DecisionGroup,
    ReviewDecisions,
    ReviewSession,
    RootMap,
    ScanCancelled,
    draft_decisions,
    write_decisions,
)
from file_toolbox.core.document_batch.models import SourceRef
from file_toolbox.core.document_batch.resume import ResumeChange, ResumePlan, resume_decisions
from file_toolbox.core.document_batch.review import ReviewBinding
from file_toolbox.gui.dialogs import document_batch_tab as tab_module
from file_toolbox.gui.dialogs.document_batch_resume import (
    ResumePreviewDialog,
    export_outlook,
    resume_lines,
    visible_text,
)
from file_toolbox.gui.task_lifecycle import TaskOutcome
from file_toolbox.gui.workers.document_batch_worker import (
    ResumeConflict,
    confirm_resume_job,
    resume_job,
)

ORDER = "Delivery to the warehouse must take place within seven days after payment."
WARRANTY = "Warranty covers defects reported within 90 days; repairs are free of charge."
NEW_FILE = "运输合同.txt"
MATERIALS = {
    "合同甲_初稿.txt": "Supplier shall respond within 24 hours; fee USD 500 per day at 15%.",
    "合同甲_修订.txt": "Supplier shall respond within 36 hours; fee USD 700 per day at 15%.",
    "合同乙_初稿.txt": "Buyer shall pay within 30 days of the invoice date; late interest is 0.05%.",
    "合同乙_修订.txt": "Buyer shall pay within 45 days of the invoice date; late interest is 0.08%.",
    "合同丙_初稿.txt": "Lease term is 12 months; deposit equals one month of rent; renewal in writing.",
    "合同丙_修订.txt": "Lease term is 18 months; deposit equals two months of rent; renewal in writing.",
    "订单丁_一.txt": ORDER,
    "订单丁_二.txt": ORDER.replace("seven", "sixty"),
    "订单丁_三.txt": ORDER.replace("seven", "ninety"),
    "订单戊_一.txt": WARRANTY,
    "订单戊_二.txt": WARRANTY.replace("90", "120"),
    "订单戊_三.txt": WARRANTY.replace("90", "180"),
    "培训计划.txt": "下学期骨干教师培训计划，第一批开班。",
    "温室养护.txt": "温室养护另行约定灌溉设备。",
    "宽带公示.txt": "宽带网络接入公示。",
    "奖金清单.txt": "奖金发放清单，本次共十人。",
    "会议纪要.txt": "会议纪要：第三季度安全生产检查安排。",
    "出差报销.txt": "出差报销须在返程后七日内提交票据。",
}
# 11 个建议组（3 对近似修订 + 2 组三份修订 + 6 份独立材料）人工拆成 12 组，逐组真实选版。
REPRESENTATIVES = (
    "合同甲_修订.txt",
    "合同乙_初稿.txt",
    "合同丙_修订.txt",
    "订单丁_三.txt",
    "订单戊_一.txt",
    "订单戊_三.txt",
    "培训计划.txt",
    "温室养护.txt",
    "宽带公示.txt",
    "奖金清单.txt",
    "会议纪要.txt",
    "出差报销.txt",
)


class FakeResume:
    """续审预览替身：记录草稿与提示，由测试决定「取消」还是「应用到当前草稿」。"""

    shown: list[FakeResume] = []
    answer: QDialog.DialogCode = QDialog.DialogCode.Rejected
    on_exec: object = None

    def __init__(self, plan, notes=(), parent=None) -> None:
        self.plan, self.notes, self.parent = plan, list(notes), parent
        FakeResume.shown.append(self)

    def exec(self):
        if FakeResume.on_exec is not None:
            FakeResume.on_exec()
        return FakeResume.answer


@pytest.fixture
def resume_dialog(monkeypatch) -> type[FakeResume]:
    FakeResume.shown, FakeResume.answer, FakeResume.on_exec = [], QDialog.DialogCode.Rejected, None
    monkeypatch.setattr(tab_module, "ResumePreviewDialog", FakeResume)
    return FakeResume


def _select(app, tab, name: str) -> None:
    tab.table.selectRow(row_of(tab, name))
    while FakePreview.started:
        FakePreview.started.pop(0).complete(extracted("预览"))
    app.processEvents()


def _twelve_groups(app, tab) -> None:
    """18 份材料：建议 11 组，人工拆成 12 组并逐组指定代表，另加 2 条人工复核。"""
    source = tab._roots().paths["r"]
    source.mkdir(exist_ok=True)
    for name, text in MATERIALS.items():
        (source / name).write_text(text, encoding="utf-8")
    scan(app, tab)
    assert len(tab._review.report.suggested_groups) == 11
    _select(app, tab, "订单戊_三.txt")
    tab.btn_split.click()
    for name in REPRESENTATIVES:
        _select(app, tab, name)
        tab.btn_reviewed.click()
    tab.cmb_signature.setCurrentIndex(1)
    for name in ("订单丁_三.txt", "培训计划.txt"):
        _select(app, tab, name)
        tab.btn_apply_review.click()
    assert len(tab._decisions.groups) == 12
    assert all(
        group.state == "reviewed" and group.representative for group in tab._decisions.groups
    )
    assert len(tab._decisions.manual_reviews) == 2


def _save_as(monkeypatch, tab, path: Path) -> None:
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(path), ""))
    tab.btn_save_decisions.click()
    assert path.is_file()


def _rescan_discarding(app, tab, monkeypatch) -> None:
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)
    scan(app, tab)


def _resume(app, tab, monkeypatch, path: Path) -> None:
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(path), ""))
    tab.btn_resume.click()
    # 预览线程结束后弹窗，明确同意后才启动第二次核对。
    worker = tab._worker
    assert worker is not None and worker.wait(20_000)
    app.processEvents()
    app.processEvents()
    if tab._task.busy:
        settle(app, tab)
    assert tab._worker is None and not tab._task.busy


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _group_of(decisions, name: str) -> DecisionGroup:
    return next(
        group for group in decisions.groups if name in {m.relative_path for m in group.members}
    )


# ---------------------------------------------------------------- AC1：入口与门禁
def test_resume_entry_requires_scan_and_is_enabled_afterwards(
    app, monkeypatch, tmp_path, resume_dialog
):
    tab = make_tab(monkeypatch, tmp_path)
    install_fake_preview(monkeypatch)
    shown = quiet_boxes(monkeypatch)

    def unexpected(*a, **k):
        raise AssertionError("未扫描时不得打开文件对话框")

    monkeypatch.setattr(QFileDialog, "getOpenFileName", unexpected)
    assert tab.btn_resume.text() == "续审…" and tab.btn_resume.isEnabled() is False
    tab._resume()
    assert shown == ["提示|请先扫描并审阅"] and resume_dialog.shown == []
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "独立.txt").write_text("独立材料。", encoding="utf-8")
    scan(app, tab)
    assert tab.btn_resume.isEnabled() and tab.btn_resume.objectName() == "btn_resume"


def test_resume_cancel_in_file_dialog_changes_nothing(app, monkeypatch, tmp_path, resume_dialog):
    tab = make_tab(monkeypatch, tmp_path)
    install_fake_preview(monkeypatch)
    _twelve_groups(app, tab)
    decisions, plan = tab._decisions, tab._plan
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: ("", ""))
    tab.btn_resume.click()
    app.processEvents()
    assert tab._worker is None and not tab._task.busy
    assert tab._decisions is decisions and tab._plan is plan and resume_dialog.shown == []


# ---------------------------------------------------------------- AC3：补件后的完整流程
def test_resume_after_new_file_keeps_old_choices_and_only_touches_memory(
    app, monkeypatch, tmp_path, resume_dialog
):
    tab = make_tab(monkeypatch, tmp_path)
    install_fake_preview(monkeypatch)
    shown = quiet_boxes(monkeypatch)
    snapshots = []
    tab._task.observe_session("document_batch", snapshots.append)
    _twelve_groups(app, tab)
    old = tmp_path / "旧决定.json"
    # 补件后重扫：页面先问是否保存，这里把 12 组人工决定另存为旧决定文件。
    (tmp_path / "src" / NEW_FILE).write_text("承运方应在三日内送达指定仓库。", encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(old), ""))
    scan(app, tab)
    assert old.is_file() and len(tab._decisions.groups) == 12
    assert tab._decisions == draft_decisions(tab._review.report), "重扫后草稿回到建议分组"
    expected = resume_decisions(old, tab._review.report).decisions  # CLI 与桌面同一规则
    # 精确加载对不上新绑定：旧界面到此只能从头复核。
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(old), ""))
    tab.btn_load_decisions.click()
    assert any(text.startswith("决定无效|人工决定与当前输入") for text in shown)
    assert tab._decisions == draft_decisions(tab._review.report)

    tab.btn_preview.click()  # 先有导出预览，续审确认后必须失效
    settle(app, tab)
    assert tab._plan is not None and tab.btn_export.isEnabled()
    before = _snapshot(tmp_path)

    # 否决：什么都不变
    _resume(app, tab, monkeypatch, old)
    assert len(resume_dialog.shown) == 1
    preview = resume_dialog.shown[0]
    assert preview.plan.decisions == expected
    assert preview.plan.retained_groups == 12 and preview.plan.pending_groups == 1
    assert preview.plan.cleared_reviews == 0 and tab._decisions == draft_decisions(
        tab._review.report
    )
    assert tab._plan is not None and "已取消续审" in tab.lbl_status.text()

    # 同意：只更新内存草稿、作废导出预览
    resume_dialog.answer = QDialog.DialogCode.Accepted
    _resume(app, tab, monkeypatch, old)
    plan = resume_dialog.shown[1].plan
    assert tab._decisions == plan.decisions == expected
    assert tab._plan is None and tab.plan_view.toPlainText() == ""
    assert tab.btn_export.isEnabled() is False
    assert plan.decisions.groups[:-1] == preview.plan.decisions.groups[:-1]
    assert plan.decisions.groups[-1].state == "pending"
    assert all(g.representative is not None for g in plan.decisions.groups[:-1])
    assert _snapshot(tmp_path) == before, "续审不得另存、导出或改动原件与旧决定"
    assert "决定未自动保存" in tab.lbl_status.text()
    assert snapshots[-1].finished and snapshots[-1].outcome is TaskOutcome.SUCCEEDED
    lines = resume_lines(plan)
    assert any("补充协议 0 组逐份复制" in line for line in lines)
    assert any("已指定代表 12 组" in line and "每组复制 1 份代表" in line for line in lines)
    assert any(str(old) in note for note in preview.notes)

    # 另存为新文件：旧决定与原件不变，普通加载可读；重启后 CLI 严格读取同一份。
    new = tmp_path / "续审后.json"
    _save_as(monkeypatch, tab, new)
    assert new.read_bytes() != old.read_bytes()
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(new), ""))
    tab.btn_load_decisions.click()
    assert tab._decisions == plan.decisions
    assert tab.table.item(row_of(tab, "合同甲_修订.txt"), 2).text() == "已审阅·代表"
    assert tab.table.item(row_of(tab, NEW_FILE), 2).text() == "待定"
    result = CliRunner().invoke(
        cli_app,
        ["document-batch", "--root", f"r={tmp_path / 'src'}", "--review", "--decisions", str(new)],
    )
    assert result.exit_code == 0, result.output
    assert "人工决定已校验：13 组，2 条人工确认" in result.output
    assert export_outlook(plan.decisions.groups).represented == 12
    assert export_outlook(plan.decisions.groups).pending == 1


def test_resume_marks_group_with_new_related_file_pending(
    app, monkeypatch, tmp_path, resume_dialog
):
    tab = make_tab(monkeypatch, tmp_path)
    install_fake_preview(monkeypatch)
    quiet_boxes(monkeypatch)
    _twelve_groups(app, tab)
    old = tmp_path / "旧决定.json"
    _save_as(monkeypatch, tab, old)
    source = tmp_path / "src"
    (source / "合同甲_副本.txt").write_bytes((source / "合同甲_初稿.txt").read_bytes())
    _rescan_discarding(app, tab, monkeypatch)
    assert (source / "合同甲_副本.txt").name in {
        d.scan.source.relative_path for d in tab._review.report.documents
    }

    resume_dialog.answer = QDialog.DialogCode.Accepted
    _resume(app, tab, monkeypatch, old)
    plan = resume_dialog.shown[0].plan
    assert plan.retained_groups == 11 and plan.cleared_reviews == 0
    affected = _group_of(plan.decisions, "合同甲_修订.txt")
    assert set(affected.members) == {
        SourceRef("r", "合同甲_初稿.txt"),
        SourceRef("r", "合同甲_修订.txt"),
    }
    assert len(affected.members) == 2
    assert affected.state == "pending" and affected.representative is None
    assert _group_of(plan.decisions, "合同甲_副本.txt").state == "pending"
    pending = [g for g in plan.decisions.groups if g.state == "pending"]
    assert len(pending) == 2 and all(
        g.representative is not None for g in plan.decisions.groups if g.state == "reviewed"
    )
    reasons = {c.source.relative_path: c.reason for c in plan.changes}
    assert reasons["合同甲_副本.txt"] == "新增材料" and reasons["合同甲_初稿.txt"]
    assert tab._decisions == plan.decisions
    assert tab.table.item(row_of(tab, "合同甲_修订.txt"), 2).text() == "待定"
    assert tab.table.item(row_of(tab, "培训计划.txt"), 2).text() == "已审阅·代表"
    assert {r.source.relative_path for r in tab._decisions.manual_reviews} == {
        "订单丁_三.txt",
        "培训计划.txt",
    }


def test_resume_marks_modified_material_group_pending(app, monkeypatch, tmp_path, resume_dialog):
    tab = make_tab(monkeypatch, tmp_path)
    install_fake_preview(monkeypatch)
    quiet_boxes(monkeypatch)
    _twelve_groups(app, tab)
    old = tmp_path / "旧决定.json"
    _save_as(monkeypatch, tab, old)
    (tmp_path / "src" / "合同乙_修订.txt").write_text(
        "Buyer shall pay within 60 days of the invoice date; late interest is 0.10%.",
        encoding="utf-8",
    )
    _rescan_discarding(app, tab, monkeypatch)

    resume_dialog.answer = QDialog.DialogCode.Accepted
    _resume(app, tab, monkeypatch, old)
    plan = resume_dialog.shown[0].plan
    assert plan.retained_groups == 11
    affected = _group_of(plan.decisions, "合同乙_修订.txt")
    assert (
        affected.state == "pending"
        and affected.representative is None
        and len(affected.members) == 2
    )
    reasons = {c.source.relative_path: c.reason for c in plan.changes}
    # 改动件的近似修订伙伴通过比较对标记（不是同名/同内容证据），整组回到待定并撤下代表。
    assert reasons == {
        "合同乙_修订.txt": "内容或输入信息变化",
        "合同乙_初稿.txt": "与新增或改动材料近似，或候选比较不完整",
    }
    assert tab._decisions == plan.decisions and len(tab._decisions.manual_reviews) == 2
    assert any(line == "  r:合同乙_修订.txt  内容或输入信息变化" for line in resume_lines(plan))


# ---------------------------------------------------------------- AC2：失效与异常
def test_resume_invalid_file_keeps_current_work(app, monkeypatch, tmp_path, resume_dialog):
    tab = make_tab(monkeypatch, tmp_path)
    install_fake_preview(monkeypatch)
    shown = quiet_boxes(monkeypatch)
    _twelve_groups(app, tab)
    decisions = tab._decisions
    bad = tmp_path / "坏文件.json"
    bad.write_text("{not json", encoding="utf-8")
    _resume(app, tab, monkeypatch, bad)
    assert any(t.startswith("无法续审|人工决定须为") for t in shown), shown
    assert tab._decisions is decisions and resume_dialog.shown == []


def test_resume_refuses_when_state_changes_during_file_dialog(
    app, monkeypatch, tmp_path, resume_dialog
):
    tab = make_tab(monkeypatch, tmp_path)
    install_fake_preview(monkeypatch)
    shown = quiet_boxes(monkeypatch)
    _twelve_groups(app, tab)
    old = tmp_path / "旧决定.json"
    _save_as(monkeypatch, tab, old)

    def changed(*a, **k):
        tab._changed(rescan=True)  # 对话框的嵌套循环里输入/扫描被换掉
        return str(old), ""

    monkeypatch.setattr(QFileDialog, "getOpenFileName", changed)
    tab.btn_resume.click()
    app.processEvents()
    assert tab._worker is None and resume_dialog.shown == []
    assert any(t.startswith("续审已中止|选择文件期间输入、扫描或人工决定已变更") for t in shown)


def test_resume_refuses_when_decisions_change_during_preview(
    app, monkeypatch, tmp_path, resume_dialog
):
    tab = make_tab(monkeypatch, tmp_path)
    install_fake_preview(monkeypatch)
    shown = quiet_boxes(monkeypatch)
    _twelve_groups(app, tab)
    old = tmp_path / "旧决定.json"
    _save_as(monkeypatch, tab, old)
    (tmp_path / "src" / NEW_FILE).write_text("承运方应在三日内送达指定仓库。", encoding="utf-8")
    _rescan_discarding(app, tab, monkeypatch)

    def edited():
        app.processEvents()
        assert not tab._task.busy
        _select(app, tab, "培训计划.txt")
        tab.btn_pending.click()

    resume_dialog.on_exec = edited
    resume_dialog.answer = QDialog.DialogCode.Accepted
    _resume(app, tab, monkeypatch, old)
    assert len(resume_dialog.shown) == 1
    assert any(t.startswith("续审未应用|预览期间输入、扫描或人工决定已变更") for t in shown)
    assert tab._decisions != resume_dialog.shown[0].plan.decisions
    assert _group_of(tab._decisions, "培训计划.txt").state == "pending"
    assert _group_of(tab._decisions, "合同甲_修订.txt").state == "pending"


def test_resume_refuses_when_material_changes_during_preview(
    app, monkeypatch, tmp_path, resume_dialog
):
    tab = make_tab(monkeypatch, tmp_path)
    install_fake_preview(monkeypatch)
    shown = quiet_boxes(monkeypatch)
    _twelve_groups(app, tab)
    old = tmp_path / "旧决定.json"
    _save_as(monkeypatch, tab, old)
    (tmp_path / "src" / NEW_FILE).write_text("承运方应在三日内送达指定仓库。", encoding="utf-8")
    _rescan_discarding(app, tab, monkeypatch)
    decisions = tab._decisions

    def edited():
        with (tmp_path / "src" / "温室养护.txt").open("a", encoding="utf-8") as stream:
            stream.write("追加一句。")

    resume_dialog.on_exec = edited
    resume_dialog.answer = QDialog.DialogCode.Accepted
    _resume(app, tab, monkeypatch, old)
    assert any(
        t.startswith("续审未应用|r:温室养护.txt 在扫描后已被修改或替换；请重新扫描后再续审")
        for t in shown
    ), shown
    assert tab._decisions is decisions


@pytest.mark.parametrize("change", ["arrival", "same_size", "removed", "decisions", "rules"])
def test_resume_rechecks_inputs_before_replacing_work(
    app, monkeypatch, tmp_path, resume_dialog, change
):
    tab = make_tab(monkeypatch, tmp_path)
    install_fake_preview(monkeypatch)
    shown = quiet_boxes(monkeypatch)
    rules = tmp_path / "规则.json"
    rules.write_text("{}", encoding="utf-8")
    tab.edt_rules.setText(str(rules))
    _twelve_groups(app, tab)
    old = tmp_path / "旧决定.json"
    _save_as(monkeypatch, tab, old)
    _rescan_discarding(app, tab, monkeypatch)
    tab.btn_preview.click()
    settle(app, tab)
    decisions, preview = tab._decisions, tab._plan
    assert preview and tab.btn_export.isEnabled()
    material = tmp_path / "src" / "会议纪要.txt"

    def edited():
        if change == "arrival":
            (material.parent / "新转发.txt").write_bytes(material.read_bytes())
        elif change == "same_size":
            info = material.stat()
            material.write_text(MATERIALS[material.name].replace("三", "四"), encoding="utf-8")
            os.utime(material, ns=(info.st_atime_ns, info.st_mtime_ns))
            assert material.stat().st_size == info.st_size
            assert material.stat().st_mtime_ns == info.st_mtime_ns
        elif change == "removed":
            material.rename(tmp_path / material.name)
        elif change == "decisions":
            old.write_text("{}", encoding="utf-8")
        else:
            rules.write_text(
                '{"rules":[{"id":"name","target":"filename","pattern":"(?P<subject>.+)"}]}',
                encoding="utf-8",
            )

    resume_dialog.on_exec = edited
    resume_dialog.answer = QDialog.DialogCode.Accepted
    _resume(app, tab, monkeypatch, old)
    assert len(resume_dialog.shown) == 1
    assert tab._decisions is decisions and tab._plan is preview
    assert any(t.startswith("续审未应用|") for t in shown), shown


def test_resume_discards_result_when_scan_changes_before_it_arrives(
    app, monkeypatch, tmp_path, resume_dialog
):
    tab = make_tab(monkeypatch, tmp_path)
    install_fake_preview(monkeypatch)
    quiet_boxes(monkeypatch)
    _twelve_groups(app, tab)
    old = tmp_path / "旧决定.json"
    _save_as(monkeypatch, tab, old)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(old), ""))
    tab.btn_resume.click()
    assert tab._task.busy
    tab._changed(rescan=True)
    settle(app, tab)
    assert resume_dialog.shown == [] and tab._decisions is None


def test_resume_cancelled_reports_cancelled_and_keeps_work(
    app, monkeypatch, tmp_path, resume_dialog
):
    tab = make_tab(monkeypatch, tmp_path)
    install_fake_preview(monkeypatch)
    quiet_boxes(monkeypatch)
    snapshots = []
    tab._task.observe_session("document_batch", snapshots.append)
    _twelve_groups(app, tab)
    old = tmp_path / "旧决定.json"
    _save_as(monkeypatch, tab, old)
    decisions = tab._decisions

    def fake_job(roots, report, path):
        def run(cancel_check, progress):
            raise ScanCancelled("测试取消")

        return run

    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(old), ""))
    monkeypatch.setattr(tab_module, "resume_job", fake_job)
    tab.btn_resume.click()
    settle(app, tab)
    assert resume_dialog.shown == [] and tab._decisions is decisions
    assert "续审预览已取消；当前人工决定未变" in tab.lbl_status.text()
    assert snapshots[-1].finished and snapshots[-1].outcome is TaskOutcome.CANCELLED


def test_resume_job_refuses_when_material_changed_after_scan(
    app, monkeypatch, tmp_path, resume_dialog
):
    tab = make_tab(monkeypatch, tmp_path)
    install_fake_preview(monkeypatch)
    shown = quiet_boxes(monkeypatch)
    _twelve_groups(app, tab)
    old = tmp_path / "旧决定.json"
    _save_as(monkeypatch, tab, old)
    (tmp_path / "src" / "奖金清单.txt").write_text("奖金发放清单，本次共十二人。", encoding="utf-8")
    _resume(app, tab, monkeypatch, old)
    assert "无法续审|有材料在扫描后已被修改、替换或无法读取；请重新扫描后再续审" in shown
    assert resume_dialog.shown == []


# ---------------------------------------------------------------- 预览内容与窄窗
def test_export_outlook_counts_supplements_separately_from_representatives():
    binding = ReviewBinding("v", ("a",), (), (), (), ())
    decisions = ReviewDecisions(
        binding,
        (
            DecisionGroup((SourceRef("a", "p.txt"),), "reviewed", SourceRef("a", "p.txt")),
            DecisionGroup((SourceRef("a", "q.txt"),), "reviewed"),
            DecisionGroup((SourceRef("a", "s.txt"),), "supplement"),
            DecisionGroup((SourceRef("a", "t.txt"),), "supplement", SourceRef("a", "t.txt")),
            DecisionGroup((SourceRef("a", "u.txt"), SourceRef("a", "v.txt"))),
        ),
    )
    outlook = export_outlook(decisions.groups)
    assert (outlook.supplement, outlook.represented, outlook.unrepresented, outlook.pending) == (
        2,
        1,
        1,
        1,
    )
    plan = ResumePlan(decisions, 4, 0, (ResumeChange(SourceRef("a", "u.txt"), "新增材料"),), ())
    text = "\n".join(resume_lines(plan))
    assert "补充协议 2 组逐份复制，无需指定代表" in text
    assert "已指定代表 1 组，每组复制 1 份代表" in text
    assert "已审阅但未指定代表 1 组、待定 1 组暂不复制" in text
    unchanged = ResumePlan(decisions, 5, 0, (), ())
    assert "待定 1 组，其中 1 组沿用上次的待定状态" in "\n".join(resume_lines(unchanged))


def test_resume_dialog_is_readable_in_narrow_view(app, monkeypatch, tmp_path, resume_dialog):
    tab = make_tab(monkeypatch, tmp_path)
    install_fake_preview(monkeypatch)
    quiet_boxes(monkeypatch)
    _twelve_groups(app, tab)
    old = tmp_path / "旧决定.json"
    _save_as(monkeypatch, tab, old)
    (tmp_path / "src" / NEW_FILE).write_text("承运方应在三日内送达指定仓库。", encoding="utf-8")
    _rescan_discarding(app, tab, monkeypatch)
    tab.resize(633, 426)
    tab.show()
    app.processEvents()
    assert tab.btn_resume.isVisible() and tab.btn_resume.width() >= 56
    assert tab.minimumSizeHint().width() <= 633
    assert tab.step_pages.geometry().bottom() < tab.btn_resume.geometry().top()
    assert tab.btn_resume.geometry().bottom() < tab.lbl_status.geometry().top()
    _resume(app, tab, monkeypatch, old)
    plan = resume_dialog.shown[0].plan
    dialog = ResumePreviewDialog(plan, ["注意：当前草稿已有未保存的人工修改。"], tab)
    dialog.resize(320, 240)
    dialog.show()
    app.processEvents()
    assert dialog.width() <= 633 and dialog.body.width() >= 200
    assert dialog.head.wordWrap() and "不会自动保存、导出或选择新版" in dialog.head.text()
    assert dialog.body.lineWrapMode() == dialog.body.LineWrapMode.WidgetWidth
    text = dialog.body.toPlainText()
    assert "保留原分组 12 组，撤下人工确认 0 条" in text
    assert "待定 1 组，其中 0 组沿用上次的待定状态" in text
    assert "r:运输合同.txt  新增材料" in text and "注意：当前草稿已有未保存" in text
    assert dialog.body.verticalScrollBar().maximum() > 0, "窄窗下靠滚动看完全部原因"
    assert dialog.btn_cancel.isDefault() and dialog.btn_apply.autoDefault() is False
    assert "续审" in dialog.windowTitle() and "共 13 组材料，1 组待定" in dialog.summary.text()
    dialog.close()


def test_resume_dialog_shows_untrusted_paths_as_plain_text():
    binding = ReviewBinding("v", ("a", "b"), (), (), (), ())
    plan = ResumePlan(
        ReviewDecisions(binding, ()),
        0,
        0,
        (ResumeChange(SourceRef("a", "x\u202e\u001b[31m.txt"), "新增材料"),),
        ((SourceRef("a", "甲\n乙.txt"), SourceRef("b", "丙\t\u200b.txt")),),
    )
    assert visible_text("甲\u202e乙\x1b\n丙\u200b") == "甲\\u202e乙\\u001b\\u000a丙\\u200b"
    lines = resume_lines(plan)
    assert any("a:x\\u202e\\u001b[31m.txt  新增材料" in line for line in lines)
    assert any("a:甲\\u000a乙.txt ↔ b:丙\\u0009\\u200b.txt" in line for line in lines)
    assert not any(char in "".join(lines) for char in ("\u202e", "\x1b", "\u200b", "\n"))


def test_cancel_during_confirmation_preserves_manual_work_and_preview(
    app, tmp_path, monkeypatch, resume_dialog
):
    tab = make_tab(monkeypatch, tmp_path)
    install_fake_preview(monkeypatch)
    quiet_boxes(monkeypatch)
    snapshots = []
    tab._task.observe_session("document_batch", snapshots.append)
    _twelve_groups(app, tab)
    old = tmp_path / "旧决定.json"
    _save_as(monkeypatch, tab, old)
    tab.btn_preview.click()
    settle(app, tab)
    decisions, preview = tab._decisions, tab._plan
    assert preview is not None

    def cancelled(*args):
        def run(cancel_check, progress):
            raise ScanCancelled("核对时取消")

        return run

    monkeypatch.setattr(tab_module, "confirm_resume_job", cancelled)
    resume_dialog.answer = QDialog.DialogCode.Accepted
    _resume(app, tab, monkeypatch, old)
    assert "未应用" in tab.lbl_status.text()
    assert tab._decisions is decisions and tab._plan is preview
    assert any("人工修改" in note and "另存" in note for note in resume_dialog.shown[0].notes)
    assert snapshots[-1].finished and snapshots[-1].outcome is TaskOutcome.CANCELLED


@pytest.mark.parametrize("stage", ["resume", "resume_apply"])
def test_cancelling_queued_result_keeps_manual_work(
    app, tmp_path, monkeypatch, resume_dialog, stage
):
    tab = make_tab(monkeypatch, tmp_path)
    install_fake_preview(monkeypatch)
    quiet_boxes(monkeypatch)
    snapshots = []
    tab._task.observe_session("document_batch", snapshots.append)
    _twelve_groups(app, tab)
    old = tmp_path / "旧决定.json"
    _save_as(monkeypatch, tab, old)
    _rescan_discarding(app, tab, monkeypatch)
    tab.btn_preview.click()
    settle(app, tab)
    decisions, preview = tab._decisions, tab._plan
    assert preview and tab.btn_export.isEnabled()
    start = tab._start
    accepted = []

    def finish_before_consumption(kind, *args, **kwargs):
        start(kind, *args, **kwargs)
        if kind != stage:
            return
        # 主线程尚未处理排队信号，此时任务中心和页面都仍允许取消。
        assert tab._worker.wait(20_000) and tab._task.busy
        if stage == "resume":
            tab._task.cancel_from_session(snapshots[-1].sequence)
        else:
            tab.btn_cancel.click()
        accepted.append(snapshots[-1].cancelling)

    monkeypatch.setattr(tab, "_start", finish_before_consumption)
    resume_dialog.answer = QDialog.DialogCode.Accepted
    _resume(app, tab, monkeypatch, old)
    assert accepted == [True]
    assert tab._decisions is decisions and tab._plan is preview and tab.btn_export.isEnabled()
    assert snapshots[-1].finished and snapshots[-1].outcome is TaskOutcome.CANCELLED
    assert len(resume_dialog.shown) == (0 if stage == "resume" else 1)


@pytest.mark.parametrize("change", ["added", "removed", "edited", "ignored"])
def test_confirmation_notices_changes_in_an_already_scanned_directory(tmp_path, change):
    root = tmp_path / "收件"
    root.mkdir()
    for i in range(33):
        (root / f"{i:02d}.txt").write_text(f"设备清单第 {i} 项", encoding="utf-8")
    roots = RootMap({"r": root})
    report = ReviewSession().build(roots)
    old = tmp_path / "选定.json"
    write_decisions(old, report, draft_decisions(report))
    preview = resume_job(roots, report, old)(lambda: False, lambda *_: None)
    source = root / "00.txt"
    copy = root / "新转发.txt"
    changed = []

    def tick(count, total, message):
        if count != 32 or changed:
            return
        changed.append(count)
        if change == "added":
            copy.write_bytes(source.read_bytes())
        elif change == "removed":
            source.rename(tmp_path / source.name)
        elif change == "edited":
            source.write_text("复核过后再次修改", encoding="utf-8")
        else:
            (root / "~$临时.docx").write_bytes(b"temp")
            (root / "校验.log").write_bytes(b"log")

    result = confirm_resume_job(roots, None, None, preview)(lambda: False, tick)
    assert changed == [32]
    if change == "ignored":
        assert result is preview
    else:
        assert isinstance(result, ResumeConflict)
        assert result.source == SourceRef("r", copy.name if change == "added" else source.name)
