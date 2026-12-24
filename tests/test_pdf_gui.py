"""PDF Tab GUI 测试:下拉框填充、单选按钮互斥分组、配置构建。

不触发真实 COM/文件操作,仅校验控件状态与逻辑。
"""

import pytest

# 用 QtWidgets 子模块做 importorskip(而非顶层 PySide6):后者只校验包可 import,
# 不触发 libEGL/libGL 原生库加载;真实 import QtWidgets 才会,缺库时应跳过而非收集失败。
pytest.importorskip("PySide6.QtWidgets")

from gui_model_helpers import cell, header, wait_page
from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QApplication  # noqa: E402

from file_toolbox.core.batch_pdf.constants import (  # noqa: E402
    DPI_DEFAULT,
    OUTPUT_SEPARATE,
    PDF_TYPE_EDITABLE,
)
from file_toolbox.gui.dialogs.pdf_tab import PDFGeneratorDialog  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def dlg(app):
    return PDFGeneratorDialog()


_ALL_KINDS = ("word", "excel", "ppt")
_DETECTED_MS_OFFICE = "已检测到 MS Office: Word/Excel/PowerPoint；预检结论,实际以执行结果为准"


def _mock_kinds(monkeypatch, available, engine="office", *, verified=False):
    """固定按类型的 Office 能力结论:真实注册表随机器而异,文案断言必须确定。"""
    from file_toolbox.core.batch_pdf.engine_manager import (
        EngineManager,
        KindAvailability,
        ProbeState,
    )

    def availability(self, kind, refresh=False, engines=None):
        if kind not in available:
            return KindAvailability(kind, ProbeState.MISSING)
        return KindAvailability(kind, ProbeState.AVAILABLE, engine, "", verified)

    monkeypatch.setattr(EngineManager, "kind_availability", availability)


# ---------- 下拉框填充 ----------


def test_visible_defaults_match_the_first_generation(dlg):
    config = dlg._build_config()
    assert dlg.ui.radio_type_editable.isChecked() and config["pdf_type"] == "editable"
    assert dlg.ui.radio_engine_auto.isChecked() and config["engine"] == "auto"
    assert dlg.ui.radio_separate.isChecked() and config["output_mode"] == "separate"
    assert dlg.ui.radio_same_dir.isChecked() and config["same_as_source"]
    dlg.ui.radio_merge.click()
    assert dlg.ui.radio_print_single.isChecked() and dlg._build_config()["print_mode"] == "single"


def test_dpi_combo_populated(dlg):
    items = [dlg.ui.combo_dpi.itemText(i) for i in range(dlg.ui.combo_dpi.count())]
    assert items == ["150", "300", "600"]
    assert dlg.ui.combo_dpi.currentText() == str(DPI_DEFAULT)


def test_paper_size_combo_contains_keep_original_and_a4(dlg):
    items = [dlg.ui.combo_paper_size.itemText(i) for i in range(dlg.ui.combo_paper_size.count())]
    assert "保持原样" in items
    assert "A4" in items
    assert dlg.ui.combo_paper_size.currentText() == "保持原样"


def test_orientation_combo_has_options(dlg):
    items = [dlg.ui.combo_orientation.itemText(i) for i in range(dlg.ui.combo_orientation.count())]
    assert set(items) == {"保持原样", "纵向", "横向"}
    assert dlg.ui.combo_orientation.currentText() == "保持原样"


def test_scale_combo_populated(dlg):
    assert dlg.ui.combo_scale.count() == 3
    # userData 应为常量值字符串
    data = [dlg.ui.combo_scale.itemData(i) for i in range(dlg.ui.combo_scale.count())]
    assert "shrink_oversized" in data


def test_rotate_combo_populated(dlg):
    items = [dlg.ui.combo_rotate.itemText(i) for i in range(dlg.ui.combo_rotate.count())]
    assert items == ["不旋转", "自动旋转匹配"]
    assert dlg.ui.combo_rotate.currentData() == "none"


def test_paper_dependent_controls_follow_selection(dlg):
    """缩放随纸张启用;旋转额外要求方向为纵向/横向(保持原样时是 no-op)。"""
    # 默认:纸张/方向均为保持原样 → 两者禁用
    assert not dlg.ui.combo_scale.isEnabled()
    assert not dlg.ui.label_scale.isEnabled()
    assert not dlg.ui.combo_rotate.isEnabled()
    assert not dlg.ui.label_rotate.isEnabled()
    # 仅选纸张 → 缩放启用,旋转仍禁用
    dlg.ui.combo_paper_size.setCurrentText("A4")
    assert dlg.ui.combo_scale.isEnabled()
    assert not dlg.ui.combo_rotate.isEnabled()
    # 再选方向 → 旋转启用
    dlg.ui.combo_orientation.setCurrentText("横向")
    assert dlg.ui.combo_rotate.isEnabled()
    # 纸张回保持原样 → 全部禁用
    dlg.ui.combo_paper_size.setCurrentText("保持原样")
    assert not dlg.ui.combo_scale.isEnabled()
    assert not dlg.ui.combo_rotate.isEnabled()


def test_scale_enablement_independent_of_pdf_type(dlg):
    """可编辑重排同样消费 scale_mode:启用只看纸张选择,与 PDF 类型无关。"""
    dlg.ui.radio_type_image.setChecked(True)  # 纸张仍保持原样 → 不启用
    assert not dlg.ui.combo_scale.isEnabled()
    dlg.ui.combo_paper_size.setCurrentText("A4")
    dlg.ui.radio_type_editable.setChecked(True)  # 可编辑 + 选纸张 → 仍启用
    assert dlg.ui.combo_scale.isEnabled()


# ---------- 单选按钮分组互斥 ----------


def test_button_groups_have_correct_sizes(dlg):
    assert len(dlg._type_group.buttons()) == 2
    assert len(dlg._engine_group.buttons()) == 3
    assert len(dlg._output_group.buttons()) == 2
    assert len(dlg._dir_group.buttons()) == 2
    assert len(dlg._print_group.buttons()) == 2


def test_selecting_image_type_does_not_clear_other_groups(dlg):
    """选图片型不应影响输出模式/输出目录等无关选项。"""
    dlg.ui.radio_merge.setChecked(True)
    dlg.ui.radio_custom_dir.setChecked(True)
    dlg.ui.radio_engine_office.setChecked(True)

    dlg.ui.radio_type_image.setChecked(True)

    assert dlg.ui.radio_type_image.isChecked()
    assert dlg.ui.radio_type_editable.isChecked() is False
    # 其它组选中状态保持不变
    assert dlg.ui.radio_merge.isChecked()
    assert dlg.ui.radio_custom_dir.isChecked()
    assert dlg.ui.radio_engine_office.isChecked()


def test_selecting_wps_engine_does_not_clear_type_or_merge(dlg):
    dlg.ui.radio_type_image.setChecked(True)
    dlg.ui.radio_merge.setChecked(True)

    dlg.ui.radio_engine_wps.setChecked(True)

    assert dlg.ui.radio_engine_wps.isChecked()
    assert dlg.ui.radio_type_image.isChecked()
    assert dlg.ui.radio_merge.isChecked()


# ---------- 配置构建 ----------


def test_build_config_defaults(dlg):
    config = dlg._build_config()
    assert config["pdf_type"] == PDF_TYPE_EDITABLE
    assert config["output_mode"] == OUTPUT_SEPARATE
    assert config["same_as_source"] is True
    assert config["dpi"] == DPI_DEFAULT
    assert config["paper_size"] == "auto"
    assert config["orientation"] == "auto"
    assert config["rotate"] == "none"
    assert "output_dir" not in config


def test_build_config_paper_size_maps_auto(dlg):
    dlg.ui.combo_paper_size.setCurrentText("A4")
    assert dlg._build_config()["paper_size"] == "A4"
    dlg.ui.combo_paper_size.setCurrentText("保持原样")
    assert dlg._build_config()["paper_size"] == "auto"


def test_build_config_rotate_maps_auto(dlg):
    dlg.ui.combo_rotate.setCurrentText("自动旋转匹配")
    assert dlg._build_config()["rotate"] == "auto"
    dlg.ui.combo_rotate.setCurrentText("不旋转")
    assert dlg._build_config()["rotate"] == "none"


def test_build_config_custom_dir_includes_output_dir(dlg):
    dlg.ui.radio_custom_dir.setChecked(True)
    dlg.ui.edit_output_dir.setText("/tmp/out")
    config = dlg._build_config()
    assert config["same_as_source"] is False
    assert "output_dir" in config


# ---------- 布局:文件选择与预览合并 ----------


def test_no_separate_list_files_widget(dlg):
    """list_files(QListWidget)已删除。"""
    assert not hasattr(dlg.ui, "list_files")


def test_no_separate_preview_group(dlg):
    """group_preview 已删除(预览并入 group_files)。"""
    assert not hasattr(dlg.ui, "group_preview")


def test_table_files_exists_with_four_columns(dlg):
    """table_files(QTableWidget)存在,4 列。"""
    assert hasattr(dlg.ui, "table_files")
    assert dlg.ui.table_files.model().columnCount() == 4
    headers = [header(dlg.ui.table_files, i) for i in range(4)]
    assert headers == ["源文件", "输出", "大小", "状态"]


def test_table_files_supports_dnd_and_multiselect(dlg):
    """table_files 继承原 list_files 的拖拽接收 + 多选能力。"""
    from PySide6.QtWidgets import QAbstractItemView

    tbl = dlg.ui.table_files
    assert tbl.acceptDrops() is True
    assert tbl.dragDropMode() == QAbstractItemView.DropOnly
    assert tbl.selectionMode() == QAbstractItemView.ExtendedSelection


def test_table_files_in_group_files(dlg):
    """table_files 是 group_files 的子控件(合并后)。"""
    assert dlg.ui.table_files.parent() is dlg.ui.group_files


# ---------- 预览:选文件后填表 ----------


def test_do_refresh_preview_populates_table(dlg, tmp_path):
    """selected_files 非空 → _do_refresh_preview 填 4 列,状态=待转换。"""

    f1 = tmp_path / "a.docx"
    f1.write_bytes(b"x" * 1234)
    f2 = tmp_path / "b.xlsx"
    f2.write_bytes(b"y" * 5678)
    dlg.selected_files = [f1, f2]

    dlg._do_refresh_preview()
    wait_page(dlg)

    tbl = dlg.ui.table_files
    assert tbl.model().rowCount() == 2
    assert cell(tbl, 0, 0) == "a.docx"
    assert cell(tbl, 0, 1) == "a.pdf"  # 分离模式预期输出
    assert cell(tbl, 0, 3) == "待转换"
    assert cell(tbl, 1, 0) == "b.xlsx"
    assert cell(tbl, 1, 1) == "b.pdf"


def test_do_refresh_preview_merge_mode_uses_merge_filename(dlg, tmp_path):
    """合并模式 → 输出列填合并文件名。"""

    f1 = tmp_path / "a.docx"
    f1.write_bytes(b"x")
    dlg.selected_files = [f1]
    dlg.ui.radio_merge.setChecked(True)

    dlg._do_refresh_preview()
    wait_page(dlg)

    assert cell(dlg.ui.table_files, 0, 1) == "合并文档.pdf"


def test_change_output_mode_after_adding_files_refreshes_preview(dlg, tmp_path):
    """先导入后选合并，修改名称、切回单独生成，预览都应跟随操作。"""
    source = tmp_path / "scan.png"
    source.touch()
    dlg.selected_files = [source]
    dlg._do_refresh_preview()
    wait_page(dlg)
    table = dlg.ui.table_files
    assert cell(table, 0, 1) == "scan.pdf"

    dlg.ui.radio_merge.click()
    wait_page(dlg)
    assert cell(table, 0, 1) == "合并文档.pdf"
    dlg.ui.edit_merge_filename.setText("汇总.pdf")
    wait_page(dlg)
    assert cell(table, 0, 1) == "汇总.pdf"
    dlg.ui.radio_separate.click()
    wait_page(dlg)
    assert cell(table, 0, 1) == "scan.pdf"


def test_do_refresh_preview_empty_files_clears_table(dlg):
    """selected_files 空 → 表清空。"""
    dlg.ui.table_files.model().replace_rows(
        [(["" for _ in range(dlg.ui.table_files.model().columnCount())], None) for _ in range(3)]
    )  # 预置一些行
    dlg.selected_files = []

    dlg._do_refresh_preview()
    wait_page(dlg)

    assert dlg.ui.table_files.model().rowCount() == 0


def test_do_refresh_preview_missing_file_size_blank(dlg, tmp_path):
    """文件不存在 → 大小列空(不崩)。"""

    dlg.selected_files = [tmp_path / "no_such.docx"]
    dlg._do_refresh_preview()  # 不应抛
    wait_page(dlg)
    assert cell(dlg.ui.table_files, 0, 2) == ""


def test_clear_files_resets_table(dlg, tmp_path):
    """_on_clear_files 清空 selected_files 与表。"""

    f = tmp_path / "a.docx"
    f.write_bytes(b"x")
    dlg.selected_files = [f]
    dlg._do_refresh_preview()
    wait_page(dlg)
    assert dlg.ui.table_files.model().rowCount() == 1

    dlg._on_clear_files()

    assert dlg.selected_files == []
    assert dlg.ui.table_files.model().rowCount() == 0


# ---------- 生成:worker 接入 ----------


def test_generate_with_no_files_shows_message(dlg, monkeypatch):
    """无文件 → 弹提示,不启动 worker。"""
    called = []
    monkeypatch.setattr(
        "file_toolbox.gui.dialogs.pdf_tab.QMessageBox.information",
        lambda *a, **k: called.append(True),
    )
    dlg.selected_files = []
    dlg._generate()
    assert called  # 弹了提示


def test_generate_starts_worker_and_disables_ui(dlg, monkeypatch, tmp_path):
    """有文件 → 创建 worker、start、UI 禁用、cancel 按钮显示。"""

    from file_toolbox.gui.workers.pdf_worker import PdfGenerateWorker

    f = tmp_path / "a.docx"
    f.write_bytes(b"x")
    dlg.selected_files = [f]

    started = []

    # 用真 PdfGenerateWorker 但 mock start 避免真起线程
    def fake_start(self):
        started.append(True)

    monkeypatch.setattr(PdfGenerateWorker, "start", fake_start)

    dlg._generate()

    assert started  # 启动了
    assert dlg.worker is not None
    assert isinstance(dlg.worker, PdfGenerateWorker)
    assert dlg.ui.btn_generate.isEnabled() is False  # UI 禁用
    # 对话框未 show 时 isVisible() 恒为 False;isHidden() 反映 setVisible 的真实意图
    assert dlg.ui.btn_cancel.isHidden() is False  # 已设为可见(取消按钮亮起)


def test_generate_refreshes_engine_info_label(dlg, monkeypatch, tmp_path):
    """_generate 调用 _refresh_engine_info_label:label_engine_info 按最新的能力证据
    刷新摘要,不停留在旧结论(回归:生成流程此前从不刷新该 label)。
    """
    from file_toolbox.gui.workers.pdf_worker import PdfGenerateWorker

    # 真实转换成功会写入"已验证"证据:生成开始时摘要应随之变化
    _mock_kinds(monkeypatch, _ALL_KINDS, verified=True)
    dlg.ui.label_engine_info.setText("构造时的旧结论")

    f = tmp_path / "a.docx"
    f.write_bytes(b"x")
    dlg.selected_files = [f]
    monkeypatch.setattr(PdfGenerateWorker, "start", lambda self: None)

    dlg._generate()

    assert dlg.ui.label_engine_info.text() == "MS Office 已验证可用: Word/Excel/PowerPoint"


def test_on_progress_updates_label_and_bar(dlg):
    """_on_progress 更新 label_progress 与 progress_bar。"""
    dlg._on_progress(2, 5, "处理中")
    assert "2/5" in dlg.ui.label_progress.text()
    assert dlg.ui.progress_bar.value() == 40  # 2/5


def test_on_generate_ok_renders_results_and_restores_ui(dlg, tmp_path, monkeypatch):
    """_on_generate_ok 只填结果态;控件恢复与引用释放等真实 finished。"""
    from pathlib import Path

    # fail>0 时 _on_generate_ok 会弹 QMessageBox.warning,无事件循环会挂 → 打桩
    monkeypatch.setattr(
        "file_toolbox.gui.dialogs.pdf_tab.QMessageBox.warning",
        lambda *a, **k: None,
    )

    results = [
        {"source": Path("a.docx"), "output": Path("a.pdf"), "success": True, "error": ""},
        {"source": Path("b.docx"), "output": Path("b.pdf"), "success": False, "error": "boom"},
    ]
    worker = _SignalWorkerStub()
    dlg._business_generation = dlg._import_generation
    dlg._task.track(worker)
    worker.finished_ok.connect(dlg._on_generate_ok)
    worker.finished.connect(dlg._on_worker_finished)
    # 真实流程中 _generate 前 _do_refresh_preview 已填好预览行,这里同构预置
    dlg.selected_files = [Path("a.docx"), Path("b.docx")]
    dlg.ui.table_files.model().replace_rows(dlg._pdf_preview_rows(dlg.selected_files))
    # 预置 UI 禁用态
    dlg.ui.btn_generate.setEnabled(False)
    dlg.ui.btn_cancel.setVisible(True)

    worker.finished_ok.emit(results)

    tbl = dlg.ui.table_files
    assert tbl.model().rowCount() == 2
    assert cell(tbl, 0, 3) == "成功"
    assert cell(tbl, 1, 3) == "失败: boom"
    assert not dlg.ui.btn_generate.isEnabled(), "结果信号不得恢复启动按钮"
    assert dlg.worker is worker, "结果信号不得提前释放线程引用"

    worker.finished.emit()

    assert dlg.worker is None
    assert dlg.ui.btn_generate.isEnabled() is True  # 真实 finished 后恢复
    # 对话框未 show,用 isHidden() 反映 setVisible(False) 的真实意图
    assert dlg.ui.btn_cancel.isHidden() is True  # 取消按钮隐藏


def test_on_generate_failed_restores_ui(dlg, monkeypatch):
    """_on_generate_failed 显示失败;恢复控件/释放引用等真实 finished。"""
    # _on_generate_failed 会弹 QMessageBox.critical,无事件循环会挂 → 打桩
    monkeypatch.setattr(
        "file_toolbox.gui.dialogs.pdf_tab.QMessageBox.critical",
        lambda *a, **k: None,
    )
    worker = _SignalWorkerStub()
    dlg._business_generation = dlg._import_generation
    dlg._task.track(worker)
    worker.failed.connect(dlg._on_generate_failed)
    worker.finished.connect(dlg._on_worker_finished)
    dlg.ui.btn_generate.setEnabled(False)
    dlg.ui.btn_cancel.setVisible(True)

    worker.failed.emit("some error")

    assert dlg.ui.label_progress.text() == "生成失败"
    assert not dlg.ui.btn_generate.isEnabled(), "结果信号不得恢复启动按钮"
    assert dlg.worker is worker, "结果信号不得提前释放线程引用"

    worker.finished.emit()

    assert dlg.worker is None
    assert dlg.ui.btn_generate.isEnabled() is True
    assert dlg.ui.btn_cancel.isHidden() is True  # 取消按钮隐藏


def test_render_results_keeps_pending_status_for_unprocessed(dlg, tmp_path):
    """取消时 results 少于表行数 → 未处理的行保持"待转换"。"""
    from pathlib import Path

    # 表里 3 行(预览态),但只拿到 1 个结果(取消)
    dlg.selected_files = [Path("a.docx"), Path("b.docx"), Path("c.docx")]
    dlg._do_refresh_preview()
    wait_page(dlg)
    results = [{"source": Path("a.docx"), "output": Path("a.pdf"), "success": True, "error": ""}]

    dlg._render_results(results)

    tbl = dlg.ui.table_files
    assert cell(tbl, 0, 3) == "成功"
    assert cell(tbl, 1, 3) == "待转换"  # 未处理
    assert cell(tbl, 2, 3) == "待转换"


# ---------- 停止 worker:不强制 terminate(COM 安全) ----------


class _FakeWorkerStub:
    """纯桩(无真实线程):模拟持 COM 的 QThread 接口供 _stop_worker 调用。

    用记录式 wait() 返回值模拟"在超时内停止"与"超时未停止"两种场景,避免在测试中
    真起 OS 线程(与 Qt 进程退出 GC 交互会导致 Windows 堆损坏 0xc0000374)。
    """

    def __init__(self, wait_returns: bool = True):
        self.cancel_called = False
        self.quit_called = False
        self.terminate_called = False
        self.wait_called_with = []
        self._running = True
        self._wait_returns = wait_returns

    def isRunning(self):
        return self._running

    def cancel(self):
        self.cancel_called = True
        self._running = False  # 协作式取消后视为停止

    def quit(self):
        self.quit_called = True

    def wait(self, timeout_ms):
        self.wait_called_with.append(timeout_ms)
        return self._wait_returns  # 由用例决定是否"及时停止"

    def terminate(self):
        self.terminate_called = True  # 不应被调用


def test_stop_worker_requests_cooperative_stop_without_blocking(dlg):
    """回归:PDF worker 持 COM,_stop_worker 只协作取消,不 quit/wait/terminate、不清引用。

    验证对正在运行的 PDF worker:
      - cancel() 被调用(协作式取消);
      - quit() 不被调用(业务 worker 无事件循环,quit 是 no-op);
      - wait() 绝不被调用(关闭清理不得同步阻塞 GUI 线程);
      - terminate() 绝不被调用(避免 COM 泄漏/死锁);
      - 引用不清空——线程释放只由真实 finished(task.finish)消费。
    """
    worker = _FakeWorkerStub(wait_returns=True)
    dlg._business_generation = dlg._import_generation
    dlg.worker = worker

    dlg._stop_worker(timeout_ms=2000)

    assert worker.cancel_called, "_stop_worker 应调用 cancel()"
    assert not worker.quit_called, "业务 worker 无事件循环,不应调用 quit()"
    assert not worker.terminate_called, "_stop_worker 绝不应调用 terminate()"
    assert worker.wait_called_with == [], "关闭清理不得同步等待运行中的 COM worker"
    assert dlg.worker is worker, "线程引用只能由真实 finished 释放"


def test_stop_worker_keeps_stopped_worker_for_pending_finished(dlg):
    """线程已停止但排队的 finished 未消费:不请求停止,引用仍留给 finish 消费。"""
    worker = _FakeWorkerStub(wait_returns=False)
    worker._running = False
    dlg._business_generation = dlg._import_generation
    dlg.worker = worker

    dlg._stop_worker(timeout_ms=100)

    assert not worker.cancel_called
    assert not worker.terminate_called
    assert worker.wait_called_with == []
    assert dlg.worker is worker


def test_stop_worker_noop_when_no_worker(dlg):
    """无 worker 或已停止 → 不抛、不调任何接口。"""
    dlg.worker = None
    dlg._stop_worker()  # 不应抛
    assert dlg.worker is None

    stopped = _FakeWorkerStub(wait_returns=True)
    stopped._running = False  # 已停止
    dlg._business_generation = dlg._import_generation
    dlg.worker = stopped
    dlg._stop_worker()
    assert not stopped.cancel_called  # isRunning()=False 分支不调 cancel


def test_dialog_exposes_logger_for_mixin_contract(dlg):
    """回归:BatchDialogMixin._cleanup_batch_dialog / _stop_worker 调用 self.logger,
    PDFGeneratorDialog 未混入 LoggableMixin,必须自行暴露 logger,否则 closeEvent
    会在清理中途抛 AttributeError。
    """
    import logging

    assert hasattr(dlg, "logger")
    assert isinstance(dlg.logger, logging.Logger)
    # _cleanup_batch_dialog 不应抛(它内部会 self.logger.debug)
    dlg._cleanup_batch_dialog()

    assert dlg.worker is None


# ---------- 文件选择包装器与扫描完成刷新 ----------
# 包装器只委托给扫描队列；整个追加队列完成后才刷新旧结果状态。


def test_on_select_files_refreshes_after_scan_completes(dlg, monkeypatch):
    """选择时不启动多余防抖，导入完成仍刷新预览。"""
    calls = {"select": 0, "refresh": 0}

    def fake_select_files(list_widget=None, auto_preview=True):
        calls["select"] += 1
        assert list_widget is None

    monkeypatch.setattr(dlg, "_select_files", fake_select_files)
    monkeypatch.setattr(
        dlg, "_do_refresh_preview", lambda: calls.__setitem__("refresh", calls["refresh"] + 1)
    )

    dlg._on_select_files()

    assert calls["select"] == 1
    assert calls["refresh"] == 0 and not dlg._preview_timer.isActive()
    dlg._import_changed = True
    dlg._after_import()
    assert calls["refresh"] == 1


def test_on_select_folder_refreshes_after_scan_completes(dlg, monkeypatch):
    """目录选择委托与队列完成后的预览刷新均保留。"""
    calls = {"select": 0, "refresh": 0}

    def fake_select_folder(list_widget=None, ask_recursive=True, auto_preview=True):
        calls["select"] += 1
        assert list_widget is None

    monkeypatch.setattr(dlg, "_select_folder", fake_select_folder)
    monkeypatch.setattr(
        dlg, "_do_refresh_preview", lambda: calls.__setitem__("refresh", calls["refresh"] + 1)
    )

    dlg._on_select_folder()

    assert calls["select"] == 1
    assert calls["refresh"] == 0 and not dlg._preview_timer.isActive()
    dlg._import_changed = True
    dlg._after_import()
    assert calls["refresh"] == 1


# ---------- 输出目录浏览(覆盖 258-260) ----------


def test_browse_output_dir_sets_edit_when_dir_chosen(dlg, monkeypatch):
    """选到目录 → edit_output_dir 被设为该目录。"""
    monkeypatch.setattr(
        "file_toolbox.gui.dialogs.pdf_tab.QFileDialog.getExistingDirectory",
        lambda *a, **k: "/some/out/dir",
    )
    dlg.ui.edit_output_dir.setText("")

    dlg._browse_output_dir()

    assert dlg.ui.edit_output_dir.text() == "/some/out/dir"


def test_browse_output_dir_unchanged_when_cancelled(dlg, monkeypatch):
    """用户取消(返回 "")→ edit_output_dir 不被改写。"""
    monkeypatch.setattr(
        "file_toolbox.gui.dialogs.pdf_tab.QFileDialog.getExistingDirectory",
        lambda *a, **k: "",
    )
    dlg.ui.edit_output_dir.setText("/keep/this")

    dlg._browse_output_dir()

    assert dlg.ui.edit_output_dir.text() == "/keep/this"


# ---------- 生成:worker 正在运行时短路(覆盖 268) ----------


class _RunningWorkerStub:
    """isRunning() 恒为 True 的 worker 桩,用于触发 _generate 的短路分支。"""

    started = False

    def isRunning(self):
        return True


def test_generate_short_circuits_when_worker_running(dlg, monkeypatch, tmp_path):
    """worker 正在运行 → _generate 直接 return,不创建/启动新 worker。"""
    from file_toolbox.gui.workers.pdf_worker import PdfGenerateWorker

    f = tmp_path / "a.docx"
    f.write_bytes(b"x")
    dlg.selected_files = [f]

    # 预置一个"运行中"的旧 worker
    pre_existing = _RunningWorkerStub()
    dlg._business_generation = dlg._import_generation
    dlg.worker = pre_existing

    started = []
    monkeypatch.setattr(PdfGenerateWorker, "start", lambda self: started.append(True))
    # _build_config 也走 controller;短路分支不应走到这里
    built = []
    monkeypatch.setattr(dlg, "_build_config", lambda: built.append(True) or {})

    dlg._generate()

    assert started == [], "worker 运行中时不应启动新 worker"
    assert built == [], "短路分支不应构建 config"
    assert dlg.worker is pre_existing, "不应替换已有 worker"


# ---------- 生成完成:写历史失败时 UI 仍恢复(覆盖 300-301) ----------


def test_on_generate_ok_partial_failure_warns_and_finish_restores(dlg, tmp_path, monkeypatch):
    """部分失败:结果槽弹出警告,但控件恢复/引用释放仍等真实 finished。"""
    from pathlib import Path

    warned = []
    monkeypatch.setattr(
        "file_toolbox.gui.dialogs.pdf_tab.QMessageBox.warning",
        lambda *a, **k: warned.append(True),
    )
    worker = _SignalWorkerStub()
    dlg._business_generation = dlg._import_generation
    dlg._task.track(worker)
    worker.finished_ok.connect(dlg._on_generate_ok)
    worker.finished.connect(dlg._on_worker_finished)
    dlg.selected_files = [Path("a.docx")]
    dlg.ui.table_files.model().replace_rows(dlg._pdf_preview_rows(dlg.selected_files))
    dlg.ui.btn_generate.setEnabled(False)
    dlg.ui.btn_cancel.setVisible(True)

    worker.finished_ok.emit(
        [{"source": Path("a.docx"), "output": Path("a.pdf"), "success": False, "error": "boom"}]
    )

    assert warned, "部分失败应在结果槽弹出警告"
    assert cell(dlg.ui.table_files, 0, 3) == "失败: boom"
    assert not dlg.ui.btn_generate.isEnabled(), "结果信号不得恢复启动按钮"
    assert dlg.worker is worker, "结果信号不得提前释放线程引用"

    worker.finished.emit()

    # except 被命中但 UI 仍恢复
    assert dlg.ui.btn_generate.isEnabled() is True
    assert dlg.worker is None
    # 表已被结果态填充(_render_results 先于警告执行)
    assert cell(dlg.ui.table_files, 0, 3) == "失败: boom"


# ---------- 取消(覆盖 314-316) ----------


class _CancellableWorkerStub:
    """带 cancel() 的 worker 桩,用于 _on_cancel。"""

    def __init__(self):
        self.cancel_called = False

    def cancel(self):
        self.cancel_called = True


class _SignalWorkerStub(QThread):
    """带真实信号、未启动线程的 worker 桩。

    用真实 QThread 信号驱动 finished_ok/failed/finished 独立到达,
    验证结果槽不恢复控件、真实 finished 才释放引用的新契约。
    """

    progress = Signal(int, int, str)
    finished_ok = Signal(list)
    failed = Signal(str)


def test_on_cancel_calls_worker_cancel_and_sets_label(dlg):
    """worker 非 None 且有 cancel → 调 cancel(),label 设为"正在取消..."。"""
    worker = _CancellableWorkerStub()
    dlg._business_generation = dlg._import_generation
    dlg.worker = worker

    dlg._on_cancel()

    assert worker.cancel_called
    assert dlg.ui.label_progress.text() == "正在取消..."


def test_on_cancel_noop_when_no_worker(dlg):
    """迟到的取消点击不能把已完成的结果覆盖成“正在取消”。"""
    dlg.worker = None
    dlg.ui.label_progress.setText("完成: 成功 3, 失败 0")

    dlg._on_cancel()

    assert dlg.ui.label_progress.text() == "完成: 成功 3, 失败 0"


# ---------- 结果渲染:results 行数超过表行数(覆盖 384 break) ----------


def test_render_results_breaks_when_results_exceed_table_rows(dlg, tmp_path):
    """表只有 1 行,results 有 2 条 → 第 2 条被 break 跳过,第 1 行仍正确更新。"""
    from pathlib import Path

    # 预置 1 行预览态
    dlg.selected_files = [Path("a.docx")]
    dlg._do_refresh_preview()
    wait_page(dlg)
    assert dlg.ui.table_files.model().rowCount() == 1

    results = [
        {"source": Path("a.docx"), "output": Path("a.pdf"), "success": True, "error": ""},
        {"source": Path("b.docx"), "output": Path("b.pdf"), "success": True, "error": ""},
    ]

    dlg._render_results(results)  # 内部 row=1 时 break,不抛 IndexError

    tbl = dlg.ui.table_files
    assert cell(tbl, 0, 3) == "成功"  # 第 1 行已更新
    assert tbl.model().rowCount() == 1  # 表行数未被扩


# ---------- 引擎检测:非 NO_COM 路径(信号桥回显) ----------


def test_detect_engines_async_path_records_callback(dlg, monkeypatch):
    """非 NO_COM 形态:置"正在检测...",调 detect_engines_async(callback=...)。

    conftest 的 autouse fixture 设了 FILE_TOOLBOX_NO_COM_DETECT=1,这里 delenv 让
    _init_engine_info 走异步分支;并 spy detect_engines_async 捕获 callback。
    回调在 GUI 线程直接调用 → emit 信号 → 槽立即更新(同线程直连)。
    """
    monkeypatch.delenv("FILE_TOOLBOX_NO_COM_DETECT", raising=False)
    _mock_kinds(monkeypatch, ("word", "excel"))

    captured = {}

    def fake_detect_engines_async(callback=None, **kwargs):
        captured["callback"] = callback

    monkeypatch.setattr(dlg._svc, "detect_engines_async", fake_detect_engines_async)

    dlg._init_engine_info()

    assert dlg.ui.label_engine_info.text() == "正在检测可用引擎..."
    assert callable(captured.get("callback"))
    # 回调内部 emit _engine_detected(同线程直连到槽),摘要立即生效
    captured["callback"]("可用引擎: MS Office")
    QApplication.processEvents()
    # 套件级文案不再原样上屏:标签是按文件类型的一行摘要,逐类明细在悬停提示
    assert dlg.ui.label_engine_info.text() == (
        "已检测到 MS Office: Word/Excel；未检测到 PowerPoint；预检结论,实际以执行结果为准"
    )
    assert "Word(doc/docx): 检测到(MS Office)" in dlg.ui.label_engine_info.toolTip()


def test_engine_echo_stale_generation_token_ignored(dlg, monkeypatch):
    """旧代次(token)的晚到结果不覆盖新状态:槽只接受最新请求。

    连续两次 _init_engine_info 使 token 前进,再以旧 token emit → label 保持
    最新请求状态,不被旧结果覆盖(AC5)。
    """
    monkeypatch.delenv("FILE_TOOLBOX_NO_COM_DETECT", raising=False)
    monkeypatch.setattr(dlg._svc, "detect_engines_async", lambda callback=None, **k: None)
    _mock_kinds(monkeypatch, _ALL_KINDS)

    dlg._init_engine_info()  # token=1
    dlg._init_engine_info()  # token=2(最新)
    dlg._engine_detected.emit(1, "旧结果: 已过期")  # 旧代次
    QApplication.processEvents()
    assert dlg.ui.label_engine_info.text() == "正在检测可用引擎..."

    dlg._engine_detected.emit(2, "新结果: MS Office")
    QApplication.processEvents()
    assert dlg.ui.label_engine_info.text() == _DETECTED_MS_OFFICE


def test_engine_echo_error_terminal_state_delivered(dlg, monkeypatch):
    """检测异常终态文案("引擎检测失败: ...")同样经信号桥回显,不停留"正在检测"。"""
    monkeypatch.delenv("FILE_TOOLBOX_NO_COM_DETECT", raising=False)

    captured = {}

    def fake_detect_engines_async(callback=None, **kwargs):
        captured["callback"] = callback

    monkeypatch.setattr(dlg._svc, "detect_engines_async", fake_detect_engines_async)
    dlg._init_engine_info()

    captured["callback"]("引擎检测失败: RuntimeError('probe boom')")
    QApplication.processEvents()

    assert dlg.ui.label_engine_info.text().startswith("引擎检测失败")


# ---------- 引擎检测回显:真实后台线程 + 真实事件循环(AC1) ----------


def _reset_engine_manager_class_state():
    """EngineManager 检测状态是类级共享,跨用例必须复位(与 test_engine_manager 的
    autouse fixture 同责,本文件按需内联)。含按 kind 双套件探测 memo 与 verified
    证据(其它文件经真实 init_* 留下的 WPS/考勤证据不得泄入本文件的能力展示断言)。"""
    from file_toolbox.core.batch_pdf.engine_manager import EngineManager

    EngineManager._cached_engines = None
    EngineManager._cache_source = None
    EngineManager._flight_subscribers = None
    EngineManager._cached_kind_probes = None
    EngineManager._verified_kinds = {}


def test_engine_echo_real_thread_reaches_label(app, monkeypatch, tmp_path):
    """真实 daemon 线程探测 + 真实事件循环:label 必到达准确终态(旧实现必红)。

    仅替换探测外部边界(_probe_registry),线程、single-flight、信号桥、事件循环
    全部真实。旧实现经无 context 的 QTimer.singleShot 从 daemon 线程投递,在锁定
    PySide6 6.11.2 上永不送达(见 Issue #123 WP-A 探针),label 停留"正在检测"。
    """
    import threading
    import time

    from file_toolbox.core.batch_pdf.engine_manager import EngineManager

    monkeypatch.chdir(tmp_path)  # 隔离数据根(engine_cache 落盘)
    monkeypatch.delenv("FILE_TOOLBOX_NO_COM_DETECT", raising=False)
    _reset_engine_manager_class_state()
    # 按类型的结论固定为 MS Office 三类可用:真实注册表随机器而异,终态文案须确定
    _mock_kinds(monkeypatch, _ALL_KINDS)

    probe_started = threading.Event()
    release = threading.Event()

    def slow_probe(prog_id: str) -> bool:
        # 探测阻塞至 release:期间事件循环持续旋转,证明检测中 GUI 线程不被冻结
        probe_started.set()
        release.wait(timeout=5)
        return prog_id == "Word.Application"

    monkeypatch.setattr(EngineManager, "_probe_registry", staticmethod(slow_probe))

    dlg = PDFGeneratorDialog()
    assert probe_started.wait(timeout=5), "探测线程未启动"
    # 检测进行中:主线程可自由处理事件(未被探测阻塞)
    spun = 0
    deadline = time.monotonic() + 0.3
    while time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)
        spun += 1
    assert spun >= 10, "检测期间 GUI 事件循环应持续运转"
    assert dlg.ui.label_engine_info.text() == "正在检测可用引擎..."

    release.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if dlg.ui.label_engine_info.text() != "正在检测可用引擎...":
            break
        time.sleep(0.005)

    assert dlg.ui.label_engine_info.text() == _DETECTED_MS_OFFICE

    dlg.close()
    _reset_engine_manager_class_state()


def test_engine_echo_survives_dialog_destroyed_mid_detection(app, monkeypatch, tmp_path):
    """检测进行中销毁对话框:晚到结果 emit 到已销毁 receiver 安全丢弃,不崩(AC1/AC5)。

    Qt 连接随 receiver 销毁自动断开;探测线程照常完成,投递无副作用。
    """
    import threading
    import time

    from PySide6.QtCore import QTimer

    from file_toolbox.core.batch_pdf.engine_manager import EngineManager

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FILE_TOOLBOX_NO_COM_DETECT", raising=False)
    _reset_engine_manager_class_state()

    release = threading.Event()

    def blocked_probe(prog_id: str) -> bool:
        release.wait(timeout=5)
        return prog_id == "Word.Application"

    monkeypatch.setattr(EngineManager, "_probe_registry", staticmethod(blocked_probe))

    dlg = PDFGeneratorDialog()
    dlg.close()
    dlg.deleteLater()
    QApplication.processEvents()
    del dlg

    release.set()  # 探测此刻才完成 → emit 到已销毁对话框
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if EngineManager._flight_subscribers is None:
            break
        time.sleep(0.005)

    assert EngineManager._flight_subscribers is None, "飞行订阅者应被正常消费清理"
    # 再转若干轮事件循环,确认无延迟投递崩溃(崩溃会直接使测试进程失败)
    for _ in range(20):
        QApplication.processEvents()
        time.sleep(0.005)
    QTimer.singleShot(0, lambda: None)  # 事件系统仍健康
    QApplication.processEvents()
    _reset_engine_manager_class_state()


def test_detect_engines_async_exception_falls_back_to_sync(dlg, monkeypatch):
    """detect_engines_async 抛异常(非 Windows/缺 pywin32)→ 直接显示预筛摘要,不停留"正在检测"。"""
    monkeypatch.delenv("FILE_TOOLBOX_NO_COM_DETECT", raising=False)
    _mock_kinds(monkeypatch, _ALL_KINDS)

    def boom_async(callback=None, **kwargs):
        raise RuntimeError("no pywin32")

    monkeypatch.setattr(dlg._svc, "detect_engines_async", boom_async)

    dlg._init_engine_info()

    assert dlg.ui.label_engine_info.text() == _DETECTED_MS_OFFICE


# ---------- 引擎提示:一行摘要 + 悬停明细 + 不撑宽页面 ----------


def test_engine_status_label_wraps_instead_of_widening_page(app):
    """引擎提示允许换行:文案再长也不抬高页面最小宽度。

    回归:不换行的 QLabel 把两行文案的宽度算进 minimumSizeHint,PDF 页最小宽度被
    撑到约 1150px(主窗口默认宽度 950px),嵌入后主窗口无法收窄。
    """
    dlg = PDFGeneratorDialog()
    dlg.ui.label_engine_info.setText("很长的引擎提示文案" * 40)

    assert dlg.ui.label_engine_info.wordWrap() is True
    assert dlg.ui.label_engine_info.minimumSizeHint().width() < 240
    assert dlg.minimumSizeHint().width() <= 900
    dlg.close()


def test_engine_status_keeps_per_kind_details_in_tooltip(dlg, monkeypatch):
    """标签只有一行摘要;逐类结论与预检限定语完整保留在悬停提示里。"""
    _mock_kinds(monkeypatch, _ALL_KINDS)

    dlg._show_engine_status()

    assert dlg.ui.label_engine_info.text() == _DETECTED_MS_OFFICE
    assert dlg.ui.label_engine_info.toolTip() == (
        "按文件类型: Word(doc/docx): 检测到(MS Office)；"
        "Excel(xls/xlsx): 检测到(MS Office)；PowerPoint(ppt/pptx): 检测到(MS Office)；"
        "预检结论,实际以执行结果为准"
    )


def test_engine_status_without_office_still_offers_pure_files(dlg, monkeypatch):
    """三类 Office 应用都未检测到:摘要说明页面仍可处理图片和 PDF。"""
    _mock_kinds(monkeypatch, ())

    dlg._show_engine_status()

    assert dlg.ui.label_engine_info.text() == "未检测到 Word/Excel/PowerPoint,仅图片和 PDF 可转换"


def test_engine_radio_tooltips_state_preference_and_fallback(dlg):
    """引擎选项是"优先"而非"仅用":提示如实说明首选套件与回退顺序。"""
    prefer_ms = "优先用 MS Office,无法启动时改用 WPS"
    assert dlg.ui.radio_engine_office.toolTip() == prefer_ms
    # auto 与 office 的尝试顺序相同(先 MS 后 WPS),提示一致
    assert dlg.ui.radio_engine_auto.toolTip() == prefer_ms
    assert dlg.ui.radio_engine_wps.toolTip() == "优先用 WPS,无法启动时改用 MS Office"


# ---------- closeEvent(覆盖 411-414) ----------


def test_close_event_cleans_up_and_closes_service(dlg, monkeypatch):
    """closeEvent 调 _cleanup_batch_dialog + svc.close() + super().closeEvent,不抛。"""
    from PySide6.QtGui import QCloseEvent

    closed = []
    monkeypatch.setattr(dlg._svc, "close", lambda: closed.append(True))

    event = QCloseEvent()
    dlg.closeEvent(event)  # 不应抛

    assert closed == [True], "svc.close() 应被调用"
    assert dlg.worker is None  # _cleanup_batch_dialog → _stop_worker 清空


# ---------- _set_ui_enabled 覆盖(顺带补强,验证取消按钮可见性翻转) ----------


def test_set_ui_enabled_toggles_cancel_button_visibility(dlg):
    """_set_ui_enabled(False) 显示取消按钮,True 隐藏。"""
    dlg._set_ui_enabled(False)
    assert dlg.ui.btn_generate.isEnabled() is False
    assert dlg.ui.btn_cancel.isHidden() is False

    dlg._set_ui_enabled(True)
    assert dlg.ui.btn_generate.isEnabled() is True
    assert dlg.ui.btn_cancel.isHidden() is True


def test_cleanup_warning_keeps_completed_rows(dlg, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    dlg.ui.table_files.model().replace_rows(
        [(["" for _ in range(dlg.ui.table_files.model().columnCount())], None) for _ in range(1)]
    )
    dlg.ui.table_files.model().rows[0][0][3] = "成功"
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    dlg._on_cleanup_warning("已完成的输出保留；资源清理失败: controlled failure")
    assert cell(dlg.ui.table_files, 0, 3) == "成功"
    assert dlg.ui.label_progress.text() == "任务结果已保留，资源清理失败"
    assert "controlled failure" in warnings[0]
