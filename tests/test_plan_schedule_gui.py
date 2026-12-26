"""计划排布 Tab GUI 测试:控件结构、选项映射、模板导出、输出目录解析、端到端生成。

不触发真实 COM,仅基于程序化生成的虚构 xlsx。UI 由
generated/ui_plan_schedule_dialog.py(Ui_PlanScheduleDialog,自 forms/plan_schedule_dialog.ui
经 pyside6-uic 生成)构建,本测试验证接入正确。
"""

import time
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# 用 QtWidgets 子模块做 importorskip(而非顶层 PySide6):后者只校验包可 import,
# 不触发 libEGL/libGL 原生库加载;真实 import QtWidgets 才会,缺库时应跳过而非收集失败。
pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QThread, Signal
from PySide6.QtGui import QCloseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from file_toolbox.core.plan_schedule import (  # noqa: E402
    ScheduleOptions,
    ScheduleResult,
)
from file_toolbox.gui.controllers.plan_schedule_controller import (  # noqa: E402
    CELL_LABELS,
    HEADERS,
    YEAR_MAX,
    YEAR_MIN,
    PlanScheduleController,
)
from file_toolbox.gui.dialogs.plan_schedule_tab import PlanScheduleTab  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parents[1]
_UI_SOURCE = _REPO_ROOT / "file_toolbox" / "gui" / "forms" / "plan_schedule_dialog.ui"


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def tab(app):
    return PlanScheduleTab()


def _make_input(make_xlsx, tmp_path, rows):
    return make_xlsx("清单.xlsx", {"S": rows})


# ==================== 控件结构 ====================


def test_tab_has_expected_table_headers(tab):
    """结果表格应预置 5 列业务表头,列数与表头一致。"""
    assert tab.ui.table.columnCount() == len(HEADERS)
    headers = [
        tab.ui.table.horizontalHeaderItem(i).text() for i in range(tab.ui.table.columnCount())
    ]
    assert headers == HEADERS


def test_tab_starts_ready(tab):
    """新建 Tab 无输入、无结果行、状态就绪、年份默认当前、格子内容默认第几天。"""
    assert tab.ui.edit_input.text() == ""
    assert tab.ui.table.rowCount() == 0
    assert tab.ui.lbl_status.text() == "就绪"
    assert tab.ui.spin_year.value() == date.today().year
    assert tab.ui.cmb_cell.currentIndex() == 0
    assert [tab.ui.cmb_cell.itemText(i) for i in range(tab.ui.cmb_cell.count())] == CELL_LABELS


def test_tab_table_header_sections_stretch(tab):
    """整表列宽 Stretch 迁移自原手写布局,由 Tab 在 setupUi 后设置(.ui 无法表达)。"""
    from PySide6.QtWidgets import QHeaderView

    mode = tab.ui.table.horizontalHeader().sectionResizeMode(0)
    assert mode == QHeaderView.ResizeMode.Stretch


# ==================== UI 生成契约(.ui 源 ↔ 生成模块 ↔ 展示常量) ====================


def _ui_root() -> ET.Element:
    return ET.parse(_UI_SOURCE).getroot()


def _ui_widget(name: str) -> ET.Element:
    widget = next((w for w in _ui_root().iter("widget") if w.get("name") == name), None)
    assert widget is not None, f".ui 源缺少控件 {name}"
    return widget


def _ui_prop(widget: ET.Element, name: str) -> ET.Element:
    prop = next((p for p in widget.findall("property") if p.get("name") == name), None)
    assert prop is not None, f".ui 中 {widget.get('name')} 缺少属性 {name}"
    return prop


def test_ui_source_registered_for_uic_regen():
    """.ui 已登记 regen_ui 映射且不在 HANDMADE,--check 实际覆盖本模块。"""
    import sys

    sys.path.insert(0, str(_REPO_ROOT))
    from scripts.regen_ui import HANDMADE, UI_SOURCES

    mapping = {m.ui_module: m.ui_file for m in UI_SOURCES}
    assert mapping.get("ui_plan_schedule_dialog.py") == "plan_schedule_dialog.ui"
    assert "ui_plan_schedule_dialog.py" not in HANDMADE
    assert _UI_SOURCE.is_file()


def test_ui_widget_object_names_preserved():
    """关键控件 objectName 与迁移前手写布局等价。"""
    names = {w.get("name") for w in _ui_root().iter("widget")}
    assert {
        "edit_input",
        "btn_browse_input",
        "btn_template",
        "edit_outdir",
        "btn_browse",
        "spin_year",
        "cmb_cell",
        "btn_generate",
        "lbl_status",
        "table",
    } <= names


def test_ui_table_columns_match_controller_headers():
    """.ui 表格列文本/列数与 controller HEADERS 契约一致。"""
    table = _ui_widget("table")
    columns = [c.findtext("property/string") for c in table.findall("column")]
    assert columns == HEADERS
    assert _ui_prop(table, "columnCount").findtext("number") == str(len(HEADERS))


def test_ui_combo_items_match_controller_cell_labels():
    """.ui 下拉框条目/默认索引与 controller CELL_LABELS 契约一致。"""
    combo = _ui_widget("cmb_cell")
    items = [i.findtext("property/string") for i in combo.findall("item")]
    assert items == CELL_LABELS
    assert _ui_prop(combo, "currentIndex").findtext("number") == "0"


def test_ui_spin_year_range_matches_controller_constants():
    """.ui 年份输入范围与 controller YEAR_MIN/YEAR_MAX 契约一致。"""
    spin = _ui_widget("spin_year")
    assert int(_ui_prop(spin, "minimum").findtext("number")) == YEAR_MIN
    assert int(_ui_prop(spin, "maximum").findtext("number")) == YEAR_MAX


# ==================== controller(无 Qt) ====================


def test_controller_build_options():
    from file_toolbox.core.plan_schedule import CELL_INDEX, CELL_NAME

    assert PlanScheduleController.build_options(None) == ScheduleOptions(
        default_year=None, cell_mode=CELL_INDEX
    )
    assert PlanScheduleController.build_options(2027, 1) == ScheduleOptions(
        default_year=2027, cell_mode=CELL_NAME
    )
    # 越界索引夹回有效范围(防御)
    assert PlanScheduleController.build_options(2027, -3).cell_mode == CELL_INDEX
    assert PlanScheduleController.build_options(2027, 99).cell_mode == CELL_NAME


def test_controller_format_progress():
    assert PlanScheduleController.format_progress(1, 2, "生成 2026年9月") == (
        "[1/2] 生成 2026年9月"
    )


def test_controller_result_rows_flags_invalid():
    from file_toolbox.core.plan_schedule import InvalidRow, PlanItem

    result = ScheduleResult(output=Path("o.xlsx"))
    result.items = [PlanItem("A", date(2026, 9, 17), date(2026, 9, 21), row=2)]
    result.invalid = [InvalidRow(3, "倒挂")]

    rows = PlanScheduleController.result_rows(result)

    assert rows[0] == (["A", "2026-09-17", "2026-09-21", "5天", "已排布"], False)
    assert rows[1] == (["第3行", "", "", "", "无效:倒挂"], True)


def test_controller_summarize():
    from file_toolbox.core.plan_schedule import InvalidRow, PlanItem

    result = ScheduleResult(output=Path("out.xlsx"))
    result.items = [PlanItem("A", date(2026, 9, 17), date(2026, 9, 21))]
    assert PlanScheduleController.summarize(result) == "已排布 1 个项点 -> out.xlsx"
    result.invalid = [InvalidRow(3, "倒挂")]
    assert PlanScheduleController.summarize(result) == "已排布 1 个项点,1 行无效 -> out.xlsx"
    assert PlanScheduleController.summarize(ScheduleResult(error_message="没有可排布的项点")) == (
        "失败:没有可排布的项点"
    )
    assert PlanScheduleController.summarize(ScheduleResult()) == "失败:未生成输出"


def test_history_summary_label_plan_schedule():
    """历史对话框对 plan_schedule 记录生成摘要行。"""
    from file_toolbox.gui.dialogs.history_dialog import _summary_label

    label = _summary_label(
        "plan_schedule",
        {"item_count": 17, "month_count": 4, "invalid_count": 2, "output": "C:/o/计划排布.xlsx"},
    )
    assert "17 项点" in label and "4 月" in label and "无效 2" in label
    assert label.endswith("→ 计划排布.xlsx")


# ==================== Tab 行为 ====================


def test_browse_input_sets_edit(tab, make_xlsx, monkeypatch):
    """清单选择对话框接通,选中路径回填输入框。"""
    src = _make_input(make_xlsx, Path("."), [["项点名称", "起始日期", "终止日期"]])
    monkeypatch.setattr(
        "file_toolbox.gui.dialogs.plan_schedule_tab.QFileDialog.getOpenFileName",
        lambda *a, **k: (str(src), ""),
    )
    tab._browse_input()
    assert tab.ui.edit_input.text() == str(src)


def test_browse_outdir_sets_edit(tab, tmp_path, monkeypatch):
    monkeypatch.setattr(
        "file_toolbox.gui.dialogs.plan_schedule_tab.QFileDialog.getExistingDirectory",
        lambda *a, **k: str(tmp_path),
    )
    tab._browse_outdir()
    assert tab.ui.edit_outdir.text() == str(tmp_path)


def test_export_template_writes_file(tab, tmp_path, monkeypatch):
    """导出模板:写盘成功并弹完成框。"""
    target = tmp_path / "模板.xlsx"
    monkeypatch.setattr(
        "file_toolbox.gui.dialogs.plan_schedule_tab.QFileDialog.getSaveFileName",
        lambda *a, **k: (str(target), ""),
    )
    infos: list[str] = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: infos.append("info"))

    tab._export_template()

    assert target.is_file()
    assert infos == ["info"]


def test_export_template_failure_shows_critical(tab, tmp_path, monkeypatch):
    """模板写盘失败 → 严重错误框,不抛异常。"""
    monkeypatch.setattr(
        "file_toolbox.gui.dialogs.plan_schedule_tab.QFileDialog.getSaveFileName",
        lambda *a, **k: (str(tmp_path / "t.xlsx"), ""),
    )
    monkeypatch.setattr(tab._svc, "write_template", MagicMock(side_effect=OSError("disk full")))
    criticals: list[str] = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: criticals.append("crit"))

    tab._export_template()

    assert criticals == ["crit"]


def test_generate_without_input_warns(tab, monkeypatch):
    """未选清单点生成 → 警告框,不启动 worker。"""
    warned: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "warning", lambda *_a, text=None, **_k: warned.append(text or _a[-1])
    )
    tab._generate()
    assert warned and "请先选择" in warned[0]
    assert tab._worker is None


def test_generate_unsupported_suffix_warns(tab, tmp_path, monkeypatch):
    """清单后缀不支持 → 警告框,不启动 worker。"""
    f = tmp_path / "清单.csv"
    f.write_text("x")
    tab.ui.edit_input.setText(str(f))
    warned: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "warning", lambda *_a, text=None, **_k: warned.append(text or _a[-1])
    )
    tab._generate()
    assert warned and "不支持的格式" in warned[0]
    assert tab._worker is None


def test_resolve_outdir_chain(tab, make_xlsx, monkeypatch, tmp_path):
    """输出目录解析优先级:输入框 > 上次设置 > 清单所在目录 > 当前目录。"""
    monkeypatch.chdir(tmp_path)
    src = _make_input(make_xlsx, tmp_path, [["项点名称", "起始日期", "终止日期"]])
    tab.ui.edit_input.setText(str(src))
    sub = tmp_path / "pick"
    sub.mkdir()

    # 1. 无输入框内容、无设置 → 清单所在目录
    assert tab._resolve_outdir() == src.parent

    # 2. 上次输出目录(settings)仍存在 → 优先于清单目录
    from file_toolbox.common import settings

    settings.set("plan_schedule/last_output_dir", str(sub))
    assert tab._resolve_outdir() == sub

    # 3. 输入框内容最优先
    tab.ui.edit_outdir.setText(str(tmp_path))
    assert tab._resolve_outdir() == tmp_path


def test_options_reads_controls(tab):
    from file_toolbox.core.plan_schedule import CELL_INDEX, CELL_NAME

    tab.ui.spin_year.setValue(2027)
    assert tab._options() == ScheduleOptions(default_year=2027, cell_mode=CELL_INDEX)

    tab.ui.cmb_cell.setCurrentIndex(1)
    assert tab._options() == ScheduleOptions(default_year=2027, cell_mode=CELL_NAME)


def test_populate_table_items_and_invalid(tab):
    """结果表格:项点行 + 无效行(浅黄底)。"""
    from file_toolbox.core.plan_schedule import InvalidRow, PlanItem

    result = ScheduleResult(output=Path("o.xlsx"))
    result.items = [PlanItem("A", date(2026, 9, 17), date(2026, 9, 21), row=2)]
    result.invalid = [InvalidRow(4, "起始日期无法识别:xx")]

    tab._populate_table(result)

    assert tab.ui.table.rowCount() == 2
    assert tab.ui.table.item(0, 0).text() == "A"
    assert tab.ui.table.item(0, 3).text() == "5天"
    assert tab.ui.table.item(0, 4).text() == "已排布"
    assert tab.ui.table.item(1, 0).text() == "第4行"
    assert "起始日期无法识别" in tab.ui.table.item(1, 4).text()
    assert tab.ui.table.item(1, 4).background().color().name().lower() == "#fff2cc"
    assert tab.ui.table.item(0, 4).background().color().name().lower() != "#fff2cc"


def test_generate_reentry_guard_while_running(tab, monkeypatch, make_xlsx, tmp_path):
    """worker 运行中重复点击不重复启动;任务未释放(含延迟关闭)一律拒绝。"""
    src = _make_input(
        make_xlsx, tmp_path, [["项点名称", "起始日期", "终止日期"], ["A", "9-17", "9-21"]]
    )
    tab.ui.edit_input.setText(str(src))
    running = _ScheduleWorkerStub()
    tab._task.track(running)

    tab._generate()

    assert tab._worker is running  # 未被替换


class _ScheduleWorkerStub(QThread):
    """带真实信号、未启动线程的生成 worker 桩:驱动 failed/finished 独立到达。

    计划排布 worker 无 cancel(同步写盘不可中断),与真实 PlanScheduleWorker 同形。
    """

    finished_ok = Signal(object)
    failed = Signal(str)


def test_on_generate_failed_shows_critical(tab, monkeypatch):
    """worker 异常信号 → 严重错误框 + 状态生成失败;释放/恢复等真实 finished。"""
    criticals: list[str] = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: criticals.append("crit"))
    worker = _ScheduleWorkerStub()
    tab._task.track(worker)
    worker.failed.connect(tab._on_generate_failed)
    worker.finished.connect(tab._on_worker_finished)
    tab.ui.btn_generate.setEnabled(False)

    worker.failed.emit("boom")

    assert criticals == ["crit"]
    assert tab.ui.lbl_status.text() == "生成失败"
    assert not tab.ui.btn_generate.isEnabled(), "结果信号不得恢复启动按钮"
    assert tab._worker is worker, "结果信号不得提前释放线程引用"

    worker.finished.emit()

    assert tab._worker is None
    assert tab.ui.btn_generate.isEnabled()


def test_close_event_stops_running_worker(tab, monkeypatch):
    """关闭时保留 worker,真正结束后再释放;无 cancel 的任务只等待。"""
    from unittest.mock import MagicMock

    worker = _ScheduleWorkerStub()
    tab._task.track(worker)
    worker.finished.connect(tab._on_worker_finished)

    event = QCloseEvent()
    tab.closeEvent(event)

    assert not event.isAccepted()
    assert tab._worker is worker
    assert tab.close_pending

    owner = MagicMock()
    monkeypatch.setattr(tab, "window", lambda: owner)
    monkeypatch.setattr(
        "file_toolbox.gui.task_lifecycle.QTimer.singleShot",
        lambda _delay, callback: callback(),
    )
    worker.finished.emit()
    assert tab._worker is None
    assert not tab.close_pending
    owner.close.assert_called_once_with()


def test_close_event_without_worker_is_noop(tab):
    """无 worker 时直接关闭,不抛错。"""
    tab.closeEvent(QCloseEvent())
    assert tab._worker is None


# ==================== 端到端 Tab 流程(真实 worker + 虚构 xlsx) ====================


def _wait_worker_done(tab, app, timeout_ms: int = 10000) -> None:
    """轮询事件循环直到 worker 结束(_on_generate_ok/_on_generate_failed 置空引用)。"""
    deadline = time.monotonic() + timeout_ms / 1000
    while tab._worker is not None:
        app.processEvents()
        if time.monotonic() > deadline:
            raise AssertionError("worker 未在超时内结束")
        time.sleep(0.01)


def test_generate_flow_success(tab, app, monkeypatch, make_xlsx, tmp_path):
    """选清单 → 生成 → worker 完成:输出落盘、表格填充、状态摘要、记录上次目录。"""
    monkeypatch.chdir(tmp_path)  # 隔离 settings/history(成功路径会写 last_output_dir)
    src = _make_input(
        make_xlsx,
        tmp_path,
        [
            ["项点名称", "起始日期", "终止日期"],
            ["A", date(2026, 9, 17), date(2026, 9, 21)],
            ["B", date(2026, 9, 21), date(2026, 9, 27)],
        ],
    )
    infos: list[str] = []
    monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_k: infos.append("info"))
    tab.ui.edit_input.setText(str(src))
    tab.ui.edit_outdir.setText(str(tmp_path / "out"))

    tab._generate()
    assert tab.ui.btn_generate.isEnabled() is False  # 生成期间禁用
    _wait_worker_done(tab, app)

    out = tmp_path / "out" / "计划排布.xlsx"
    assert out.is_file()
    assert tab.ui.btn_generate.isEnabled() is True
    assert tab.ui.table.rowCount() == 2
    assert "已排布 2 个项点" in tab.ui.lbl_status.text()
    assert infos == ["info"]
    from file_toolbox.common import settings

    assert settings.get("plan_schedule/last_output_dir") == str(tmp_path / "out")


def test_generate_flow_all_invalid_warns(tab, app, monkeypatch, make_xlsx, tmp_path):
    """全部行无效 → 警告框 + 状态栏失败,不写输出。"""
    monkeypatch.chdir(tmp_path)
    src = _make_input(
        make_xlsx,
        tmp_path,
        [["项点名称", "起始日期", "终止日期"], ["倒挂", date(2026, 9, 2), date(2026, 9, 1)]],
    )
    warns: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warns.append("warn"))
    tab.ui.edit_input.setText(str(src))
    tab.ui.edit_outdir.setText(str(tmp_path))

    tab._generate()
    _wait_worker_done(tab, app)

    assert warns == ["warn"]
    assert tab.ui.lbl_status.text().startswith("失败:")
    assert not (tmp_path / "计划排布.xlsx").exists()


@pytest.fixture
def review_page(monkeypatch, tmp_path, app):
    monkeypatch.chdir(tmp_path)
    for method in ("information", "critical", "warning"):
        monkeypatch.setattr(QMessageBox, method, lambda *a, **kw: None)
    page = PlanScheduleTab()
    page.ui.spin_year.setValue(2028)
    page.ui.edit_outdir.setText(str(tmp_path / "交付"))
    yield page
    _wait_worker_done(page, app)
    page.close()


def _review(page, app):
    page.ui.btn_preview.click()
    assert not page.ui.btn_generate.isEnabled()
    _wait_worker_done(page, app)


def test_review_selects_sheet_and_duplicate_column_before_writing(
    review_page, app, make_xlsx, tmp_path
):
    from contextlib import closing

    from openpyxl import load_workbook

    src = make_xlsx(
        "交接.xlsx",
        {
            "封面": [["月报"]],
            "本月": [
                ["三月排布"],
                ["项点名称", "起始日期", "起始日期", "终止日期"],
                ["南线", "3-5", "3-1", "3-6"],
                ['="北线"', "=C3", "=C3", "=D3"],
            ],
        },
    )
    ui = review_page.ui
    ui.edit_input.setText(str(src))
    _review(review_page, app)
    assert ui.cmb_sheet.currentText() == "封面"
    assert not ui.btn_generate.isEnabled() and "表头" in ui.lbl_status.text()
    ui.cmb_sheet.setCurrentText("本月")
    _review(review_page, app)
    assert not ui.btn_generate.isEnabled()
    assert all(coord in ui.lbl_status.text() for coord in ("B2", "C2"))
    ui.cmb_start.setCurrentIndex(ui.cmb_start.findData("C"))
    _review(review_page, app)
    assert "C2" in ui.cmb_start.currentText() and "D2" in ui.cmb_end.currentText()
    assert ui.table.rowCount() == 2 and ui.table.item(0, 3).text() == "6天"
    assert "3" in ui.table.verticalHeaderItem(0).text()
    assert "待排布" in ui.table.item(0, 4).text()
    assert all(s in ui.table.item(1, 4).text() for s in ("A4", "C4", "D4"))
    assert all(
        s in ui.lbl_status.text()
        for s in ("2028-03-01", "2028-03-06", "并行", "公式", "计划排布.xlsx")
    )
    ui.chk_issues.click()
    assert ui.table.isRowHidden(0) and not ui.table.isRowHidden(1)
    ui.table.setCurrentCell(1, 0)
    assert "C4" in ui.lbl_detail.text()
    assert not (tmp_path / "交付").exists()
    assert not (tmp_path / ".file_toolbox" / "history").exists()
    ui.btn_generate.click()
    _wait_worker_done(review_page, app)
    with closing(load_workbook(tmp_path / "交付" / "计划排布.xlsx")) as book:
        assert book.active["A3"].value == "南线" and book.active["G3"].value == 6


def test_review_needs_fresh_input_after_worksheet_edit(review_page, app, make_xlsx, tmp_path):
    src = make_xlsx("排布.xlsx", {"新表": [["项点名称", "开始", "结束"], ["甲", "2-28", "3-1"]]})
    ui = review_page.ui
    ui.edit_input.setText(str(src))
    _review(review_page, app)
    assert ui.table.item(0, 3).text() == "3天"
    make_xlsx("排布.xlsx", {"新表": [["项点名称", "开始", "结束"], ["乙", "2-28", "3-1"]]})
    ui.btn_generate.click()
    _wait_worker_done(review_page, app)
    assert "重新预览" in ui.lbl_status.text() and not ui.btn_generate.isEnabled()
    assert not (tmp_path / "交付").exists()
    _review(review_page, app)
    assert ui.table.item(0, 0).text() == "乙" and ui.btn_generate.isEnabled()


@pytest.mark.parametrize("change", ["year", "cell", "out", "input"])
def test_review_scope_changes_do_not_fall_back_to_first_sheet(
    review_page, app, make_xlsx, tmp_path, change
):
    src = make_xlsx("清单.xlsx", {"表1": [["项点名称", "开始", "结束"], ["甲", "3-1", "3-1"]]})
    ui = review_page.ui
    ui.edit_input.setText(str(src))
    _review(review_page, app)
    if change == "year":
        ui.spin_year.setValue(2030)
    elif change == "cell":
        ui.cmb_cell.setCurrentIndex(1)
    elif change == "out":
        ui.edit_outdir.setText(str(tmp_path / "邻近"))
    else:
        ui.edit_input.clear()
        ui.edit_input.setText(str(src))
    assert not ui.btn_generate.isEnabled() and ui.table.rowCount() == 0
    review_page._generate()
    assert not review_page._task.busy and "预览" in ui.lbl_status.text()
    assert not (tmp_path / "交付").exists() and not (tmp_path / "邻近").exists()


def test_schedule_preserves_selected_directory_and_reuses_it(review_page, app, make_xlsx, tmp_path):
    src = make_xlsx("清单.xlsx", {"表1": [["项点名称", "开始", "结束"], ["甲", "3-1", "3-1"]]})
    chosen = tmp_path / "分组　"
    nearby = tmp_path / "分组"
    chosen.mkdir()
    nearby.mkdir()
    ui = review_page.ui
    ui.edit_input.setText(str(src))
    ui.edit_outdir.setText(str(chosen))
    ui.btn_generate.click()
    _wait_worker_done(review_page, app)
    assert [p.name for p in chosen.iterdir()] == ["计划排布.xlsx"]
    assert not list(nearby.iterdir())
    ui.edit_outdir.clear()
    assert str(review_page._resolve_outdir()) == str(chosen)


@pytest.mark.parametrize("operation", ["preview", "confirm", "close"])
def test_review_waits_for_reader_and_discards_stale_work(
    review_page, app, make_xlsx, tmp_path, monkeypatch, operation
):
    from threading import Event

    src = make_xlsx("本月.xlsx", {"本月": [["项点名称", "开始", "结束"], ["甲", "3-1", "3-6"]]})
    page = review_page
    ui = page.ui
    ui.edit_input.setText(str(src))
    if operation == "confirm":
        _review(page, app)
    entered, release = Event(), Event()
    preview = page._svc.preview

    def paused(*args):
        result = preview(*args)
        entered.set()
        assert release.wait(10)
        return result

    monkeypatch.setattr(page._svc, "preview", paused)
    button = ui.btn_generate if operation == "confirm" else ui.btn_preview
    button.click()
    worker = page._worker
    try:
        assert entered.wait(5)
        assert worker.isRunning() and not ui.btn_preview.isEnabled()
        assert not ui.btn_generate.isEnabled() and not ui.edit_input.isEnabled()
        page._generate()
        assert page._worker is worker
        if operation == "close":
            event = QCloseEvent()
            page.closeEvent(event)
            assert not event.isAccepted() and page.close_pending
        else:
            ui.spin_year.setValue(2029)
            ui.spin_year.setValue(2028)
    finally:
        release.set()
        _wait_worker_done(page, app)
        app.processEvents()
    if operation == "close":
        assert not page.close_pending
    else:
        assert not ui.btn_generate.isEnabled() and "重新预览" in ui.lbl_status.text()
        assert ui.table.rowCount() == 0
    assert not (tmp_path / "交付").exists()
    assert not (tmp_path / ".file_toolbox" / "history").exists()


def test_review_rechecks_selected_rows_even_when_version_is_unchanged(
    review_page, app, make_xlsx, tmp_path, monkeypatch
):
    from dataclasses import replace

    src = make_xlsx("本月.xlsx", {"本月": [["项点名称", "开始", "结束"], ["甲", "3-1", "3-6"]]})
    ui = review_page.ui
    ui.edit_input.setText(str(src))
    _review(review_page, app)
    preview = review_page._svc.preview

    def changed(*args):
        result = preview(*args)
        return replace(result, items=(replace(result.items[0], name="乙"),))

    monkeypatch.setattr(review_page._svc, "preview", changed)
    ui.btn_generate.click()
    _wait_worker_done(review_page, app)
    assert "重新预览" in ui.lbl_status.text() and not ui.btn_generate.isEnabled()
    assert not (tmp_path / "交付").exists()


def test_review_output_change_or_failure_requires_new_review(
    review_page, app, make_xlsx, tmp_path, monkeypatch
):
    from file_toolbox.common import settings

    src = make_xlsx("本月.xlsx", {"本月": [["项点名称", "开始", "结束"], ["甲", "3-1", "3-6"]]})
    ui = review_page.ui
    ui.edit_input.setText(str(src))
    ui.edit_outdir.clear()
    _review(review_page, app)
    chosen = tmp_path / "另选"
    chosen.mkdir()
    settings.set("plan_schedule/last_output_dir", str(chosen))
    ui.btn_generate.click()
    _wait_worker_done(review_page, app)
    assert "重新预览" in ui.lbl_status.text()
    assert not review_page._task.busy and not ui.btn_generate.isEnabled()
    assert not list(chosen.iterdir())
    ui.edit_outdir.setText(str(src))
    _review(review_page, app)
    assert "不是目录" in ui.lbl_status.text() and not ui.btn_generate.isEnabled()
    ui.edit_outdir.clear()
    _review(review_page, app)
    assert str(chosen) in ui.lbl_status.text()
    monkeypatch.setattr(settings, "set", MagicMock(side_effect=OSError("无权限")))
    ui.btn_generate.click()
    _wait_worker_done(review_page, app)
    assert "无权限" in ui.lbl_status.text() and "已生成" in ui.lbl_status.text()
    assert (chosen / "计划排布.xlsx").exists()


def test_review_keeps_entered_values_next_to_errors(review_page, app, make_xlsx):
    src = make_xlsx(
        "排布.xlsx",
        {
            "本月": [
                ["项点名称", "起始日期", "终止日期"],
                ["北段", "3-9", "3-8"],
                ["南段", None, "3-7"],
                ['="西段"', "=B2", "=C2"],
            ],
        },
    )
    ui = review_page.ui
    ui.edit_input.setText(str(src))
    _review(review_page, app)
    assert not ui.btn_generate.isEnabled()
    assert [ui.table.item(0, c).text() for c in range(3)] == ["北段", "3-9", "3-8"]
    assert [ui.table.item(1, c).text() for c in range(3)] == ["南段", "(空)", "3-7"]
    ui.table.setCurrentCell(0, 0)
    assert all(t in ui.lbl_detail.text() for t in ("第2行", "北段", "早于"))
    ui.table.setCurrentCell(2, 0)
    detail = ui.lbl_detail.text()
    assert all(t in detail for t in ("A4", "B4", "C4"))
    assert detail.count("重算") == 1
    assert all(ui.table.item(2, c).text() == "待核对" for c in range(3))


@pytest.mark.parametrize("fail_at", [1, 2, 3])
def test_review_cannot_read_last_directory(
    review_page, app, make_xlsx, tmp_path, monkeypatch, fail_at
):
    from file_toolbox.common import settings

    src = make_xlsx("排班.xlsx", {"本月": [["项点名称", "开始", "结束"], ["东段", "3-1", "3-2"]]})
    ui = review_page.ui
    ui.edit_input.setText(str(src))
    ui.edit_outdir.clear()
    get_last = MagicMock(side_effect=[str(tmp_path)] * (fail_at - 1) + [OSError("设置不可读")])
    monkeypatch.setattr(settings, "get", get_last)
    review_page._preview()
    _wait_worker_done(review_page, app)
    if fail_at == 3:
        assert ui.btn_generate.isEnabled()
        review_page._generate()
        _wait_worker_done(review_page, app)
    assert not ui.btn_generate.isEnabled()
    assert "设置不可读" in ui.lbl_status.text() and "输出目录" in ui.lbl_status.text()
    assert not (tmp_path / "计划排布.xlsx").exists()
    ui.edit_outdir.setText(str(tmp_path / "手选"))
    _review(review_page, app)
    assert ui.btn_generate.isEnabled() and "手选" in ui.lbl_status.text()
    assert not (tmp_path / "手选").exists()


def test_new_duplicate_column_requires_selection_after_automatic_choice(
    review_page, app, make_xlsx, tmp_path
):
    def write_sheet(duplicate):
        return make_xlsx(
            "排班.xlsx",
            {
                "三月": [
                    ["项点名称", "开始", "开始" if duplicate else "备注", "结束"],
                    ["南段", "3-5" if duplicate else "3-1", "3-1", "3-6"],
                ]
            },
        )

    ui = review_page.ui
    ui.edit_input.setText(str(write_sheet(False)))
    _review(review_page, app)
    assert ui.cmb_start.currentData() == "B" and ui.table.item(0, 3).text() == "6天"
    write_sheet(True)
    ui.btn_generate.click()
    _wait_worker_done(review_page, app)
    assert not ui.btn_generate.isEnabled()
    _review(review_page, app)
    assert not ui.btn_generate.isEnabled() and ui.cmb_start.currentIndex() == -1
    assert all(cell in ui.lbl_status.text() for cell in ("B1", "C1"))
    assert not (tmp_path / "交付").exists()
    ui.cmb_start.setCurrentIndex(ui.cmb_start.findData("C"))
    _review(review_page, app)
    write_sheet(True)
    _review(review_page, app)
    assert ui.cmb_start.currentData() == "C" and ui.table.item(0, 3).text() == "6天"
    assert ui.btn_generate.isEnabled()


@pytest.mark.parametrize("operation", ["get", "set"])
def test_schedule_settings_wait_never_holds_gui_thread(
    review_page, app, make_xlsx, monkeypatch, tmp_path, operation
):
    from threading import Event

    from PySide6.QtCore import QTimer

    from file_toolbox.common import settings

    ui = review_page.ui
    src = make_xlsx("工作.xlsx", {"三月": [["项点名称", "开始", "结束"], ["甲", "3-1", "3-6"]]})
    ui.edit_input.setText(str(src))
    ui.edit_outdir.clear()
    if operation == "set":
        _review(review_page, app)
    original = getattr(settings, operation)
    entered, release, tick = Event(), Event(), Event()
    thread = app.thread()
    calls = []

    def waiting(*args):
        calls.append(QThread.currentThread() is thread)
        entered.set()
        if not calls[-1]:
            assert release.wait(10)
        return original(*args)

    monkeypatch.setattr(settings, operation, waiting)
    action = ui.btn_preview if operation == "get" else ui.btn_generate
    action.click()
    try:
        deadline = time.monotonic() + 5
        while not entered.is_set() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        assert entered.is_set() and not any(calls)
        QTimer.singleShot(0, tick.set)
        app.processEvents()
        assert tick.is_set() and review_page._task.busy
        assert not ui.btn_preview.isEnabled() and not ui.btn_generate.isEnabled()
    finally:
        release.set()
        _wait_worker_done(review_page, app)
    assert not any(calls)
    assert (tmp_path / "计划排布.xlsx").is_file() == (operation == "set")
