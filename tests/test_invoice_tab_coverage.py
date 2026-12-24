"""invoice_tab GUI 测试:文件管理、解析、表格填充、导出(mock QFileDialog)。

解析经后台 worker(子项 4.3),_parse 不再同步填充。测试用 _wait_parse 等待
worker 线程结束并 flush 事件,使跨线程的 finished_ok 槽在主线程执行后再断言。
"""

import pytest

pytest.importorskip("PySide6.QtWidgets")

from pathlib import Path

from gui_model_helpers import wait_page
from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.gui.dialogs.invoice_tab import InvoiceTab


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def tab(app, tmp_path):
    t = InvoiceTab()
    t._history = JsonHistoryStore(tmp_path)
    return t


def _wait_parse(tab) -> None:
    """等待 tab._parse 启动的后台 worker 完成,并投递 finished_ok 槽到主线程。

    worker 解析真实小 XML 文件极快,wait(5s) 即结束;之后 processEvents 让
    queued 的 finished_ok(_on_parse_ok) 在主线程跑,完成表格填充。
    用 QApplication.instance() 取当前应用(与各 test 的 app fixture 同一实例)。
    """
    worker = tab._parse_worker
    if worker is None:
        return
    worker.wait(5000)
    # 跨线程 queued 信号需主线程事件循环 flush
    app = QApplication.instance()
    if app is not None:
        app.processEvents()
        if tab._parse_worker is not None:
            app.processEvents()


def _xml(path: Path, num: str) -> Path:
    path.write_text(
        f'<?xml version="1.0"?><EInvoice>'
        f"<Header><InherentLabel><GeneralOrSpecialVAT><LabelName>增值税专用发票</LabelName></GeneralOrSpecialVAT></InherentLabel></Header>"
        f"<EInvoiceData><SellerInformation><SellerName>s{num}</SellerName><SellerIdNum>sid</SellerIdNum></SellerInformation>"
        f"<BuyerInformation><BuyerName>b{num}</BuyerName><BuyerIdNum>bid</BuyerIdNum></BuyerInformation>"
        f"<BasicInformation><TotalAmWithoutTax>1</TotalAmWithoutTax><TotalTaxAm>0.13</TotalTaxAm>"
        f"<TotalTax-includedAmount>1.13</TotalTax-includedAmount>"
        f"<TotalTax-includedAmountInChinese>圆</TotalTax-includedAmountInChinese>"
        f"<Drawer>x</Drawer></BasicInformation></EInvoiceData>"
        f"<TaxSupervisionInfo><InvoiceNumber>{num}</InvoiceNumber><IssueTime>2026-05-19</IssueTime></TaxSupervisionInfo>"
        f"</EInvoice>",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# 文件管理
# ---------------------------------------------------------------------------


def test_add_files(tab, monkeypatch, tmp_path):
    f1 = _xml(tmp_path / "1.xml", "1")
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a, **k: ([str(f1)], ""))
    tab._add_files()
    wait_page(tab)
    assert len(tab._files) == 1
    assert tab.ui.list_files.model().rowCount() == 1


def test_add_files_multiple(tab, monkeypatch, tmp_path):
    f1 = _xml(tmp_path / "1.xml", "1")
    f2 = _xml(tmp_path / "2.xml", "2")
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a, **k: ([str(f1), str(f2)], ""))
    tab._add_files()
    wait_page(tab)
    assert len(tab._files) == 2


def test_add_folder_non_recursive(tab, monkeypatch, tmp_path):
    _xml(tmp_path / "1.xml", "1")
    (tmp_path / "ignore.txt").write_text("x")
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(tmp_path))
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)
    tab._add_folder()
    wait_page(tab)
    assert len(tab._files) == 1
    assert tab._files[0].suffix == ".xml"


def test_add_folder_recursive(tab, monkeypatch, tmp_path):
    _xml(tmp_path / "1.xml", "1")
    sub = tmp_path / "sub"
    sub.mkdir()
    _xml(sub / "2.xml", "2")
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(tmp_path))
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    tab._add_folder()
    wait_page(tab)
    assert len(tab._files) == 2


def test_add_folder_cancelled(tab, monkeypatch):
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "")
    tab._add_folder()
    wait_page(tab)
    assert tab._files == []


def test_add_folder_dedup(tab, monkeypatch, tmp_path):
    """重复文件不重复加入(行 75-77)。"""
    f1 = _xml(tmp_path / "1.xml", "1")
    tab._files.append(f1)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(tmp_path))
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)
    tab._add_folder()
    wait_page(tab)
    assert len(tab._files) == 1  # 不重复


def test_clear(tab, tmp_path):
    tab._file_model.replace_paths([tmp_path / "a.xml"])
    tab._file_model.replace_paths(list(tab._files))
    tab._result = object()  # 非 None
    tab._clear()
    assert tab._files == []
    assert tab.ui.list_files.model().rowCount() == 0
    assert tab._result is None
    assert tab.ui.btn_export.isEnabled() is False
    assert tab.ui.lbl_status.text() == "就绪"


def test_browse_outdir(tab, monkeypatch, tmp_path):
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(tmp_path))
    tab._browse_outdir()
    assert tab.ui.edit_outdir.text() == str(tmp_path)


def test_browse_outdir_cancelled(tab, monkeypatch):
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "")
    tab._browse_outdir()
    assert tab.ui.edit_outdir.text() == ""


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


def test_parse_no_files_warns(tab, monkeypatch):
    warned = []
    monkeypatch.setattr(
        QMessageBox, "warning", lambda *a, **k: warned.append(1) or QMessageBox.StandardButton.Ok
    )
    tab._parse()
    assert warned


def test_parse_success(tab, tmp_path):
    f1 = _xml(tmp_path / "1.xml", "1")
    tab._file_model.replace_paths([f1])
    tab._parse()
    _wait_parse(tab)
    assert tab._result is not None
    assert len(tab._result.invoices) == 1
    assert tab.ui.btn_export.isEnabled()
    assert tab.ui.table.model().rowCount() == 1


def test_parse_mixed_results(tab, tmp_path):
    """含坏文件 → failed 非空,status 反映。"""
    f1 = _xml(tmp_path / "1.xml", "1")
    bad = tmp_path / "bad.xml"
    bad.write_text("not xml", encoding="utf-8")
    tab._file_model.replace_paths([f1, bad])
    tab._parse()
    _wait_parse(tab)
    assert len(tab._result.failed) == 1


def test_populate_table_duplicate_color(tab, tmp_path):
    """mark 策略下重复行黄底(行 135-136)。

    直接构造 ParseResult 让 _populate_table 渲染重复标记行。
    """
    from file_toolbox.core.invoice.types import Invoice, ParseResult

    inv1 = Invoice(
        invoice_number="111",
        invoice_type="",
        issue_date="",
        seller_name="",
        seller_tax_id="",
        seller_addr="",
        seller_tel="",
        seller_bank="",
        seller_account="",
        buyer_name="",
        buyer_tax_id="",
        buyer_addr="",
        buyer_tel="",
        buyer_bank="",
        buyer_account="",
        amount_without_tax="",
        tax_amount="",
        amount_with_tax="",
        amount_chinese="",
        drawer="",
        remark="",
        items=[],
        source_file="a.xml",
        parse_method="xml",
    )
    inv2 = Invoice(
        invoice_number="111",
        invoice_type="",
        issue_date="",
        seller_name="",
        seller_tax_id="",
        seller_addr="",
        seller_tel="",
        seller_bank="",
        seller_account="",
        buyer_name="",
        buyer_tax_id="",
        buyer_addr="",
        buyer_tel="",
        buyer_bank="",
        buyer_account="",
        amount_without_tax="",
        tax_amount="",
        amount_with_tax="",
        amount_chinese="",
        drawer="",
        remark="",
        items=[],
        source_file="b.xml",
        parse_method="xml",
        is_duplicate=True,
    )
    tab._result = ParseResult(invoices=[inv1, inv2], duplicates=[], failed=[])
    tab._populate_table()
    assert tab.ui.table.model().rowCount() == 2


def test_populate_table_pdf_color(tab):
    """pdf 解析行灰底(行 137-138)。"""
    from file_toolbox.core.invoice.types import Invoice, ParseResult

    inv = Invoice(
        invoice_number="1",
        invoice_type="",
        issue_date="",
        seller_name="",
        seller_tax_id="",
        seller_addr="",
        seller_tel="",
        seller_bank="",
        seller_account="",
        buyer_name="",
        buyer_tax_id="",
        buyer_addr="",
        buyer_tel="",
        buyer_bank="",
        buyer_account="",
        amount_without_tax="",
        tax_amount="",
        amount_with_tax="",
        amount_chinese="",
        drawer="",
        remark="",
        items=[],
        source_file="a.pdf",
        parse_method="pdf",
    )
    tab._result = ParseResult(invoices=[inv], duplicates=[], failed=[])
    tab._populate_table()
    assert tab.ui.table.model().rowCount() == 1


def test_dedupe_strategy_and_format(tab):
    """_dedupe_strategy / _format 委托 controller(行 94-98)。"""
    s = tab._dedupe_strategy()
    assert isinstance(s, str)
    f = tab._format()
    assert isinstance(f, str)


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------


def test_export_no_data_warns(tab, monkeypatch):
    warned = []
    monkeypatch.setattr(
        QMessageBox, "warning", lambda *a, **k: warned.append(1) or QMessageBox.StandardButton.Ok
    )
    tab._result = None
    tab._export()
    assert warned


def test_export_success(tab, monkeypatch, tmp_path):
    f1 = _xml(tmp_path / "1.xml", "1")
    tab._file_model.replace_paths([f1])
    tab._parse()
    _wait_parse(tab)
    tab.ui.edit_outdir.setText(str(tmp_path / "out"))
    info_calls = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda *a, **k: info_calls.append(1) or QMessageBox.StandardButton.Ok,
    )
    tab._export()
    assert (tmp_path / "out" / "发票结果.xlsx").exists()
    assert info_calls


@pytest.mark.parametrize("failure", ["json", "history", "settings"])
def test_export_warning_keeps_real_paths(tab, tmp_path, monkeypatch, failure):
    """第二种格式或收尾失败时仍能找到已提交的文件。"""
    from file_toolbox.common import settings

    monkeypatch.chdir(tmp_path)
    source = _xml(tmp_path / "1.xml", "001")
    tab._file_model.replace_paths([source])
    tab._parse()
    wait_page(tab)
    tab.ui.rb_both.setChecked(True)
    tab.ui.edit_outdir.setText(str(tmp_path))
    report = tmp_path / "发票结果.json"

    def fault(*args, **kwargs):
        raise OSError("无剩余空间")

    if failure == "json":
        report.mkdir()
    elif failure == "history":
        monkeypatch.setattr(JsonHistoryStore, "add_record", fault)
    else:
        monkeypatch.setattr(settings, "set", fault)
    messages = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: messages.append(args[2]))
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: pytest.fail(str(args[2])))
    monkeypatch.setattr(QMessageBox, "information", lambda *args: pytest.fail(str(args[2])))
    tab._export()
    workbook = tmp_path / "发票结果.xlsx"
    assert workbook.is_file() and len(messages) == 1
    assert str(workbook) in messages[0] and str(report) in messages[0]
    if failure == "json":
        assert report.is_dir() and "导出失败" in messages[0]
        assert settings.get("invoice/last_output_dir") is None
    else:
        assert report.is_file() and "无剩余空间" in messages[0]


def test_export_failure_critical(tab, monkeypatch, tmp_path):
    """导出抛异常 → critical 提示(行 160-162)。"""
    f1 = _xml(tmp_path / "1.xml", "1")
    tab._file_model.replace_paths([f1])
    tab._parse()
    _wait_parse(tab)
    tab.ui.edit_outdir.setText(str(tmp_path))
    # mock svc.export 抛异常
    tab._svc = type(tab._svc)()
    monkeypatch.setattr(
        tab._svc, "export", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    crit_calls = []
    monkeypatch.setattr(
        QMessageBox,
        "critical",
        lambda *a, **k: crit_calls.append(1) or QMessageBox.StandardButton.Ok,
    )
    tab._export()
    assert crit_calls


def test_export_default_outdir(tab, monkeypatch, tmp_path):
    """输出框为空且无上次目录 → 默认首个源文件所在目录(回归:曾落到"."即程序目录)。"""
    monkeypatch.chdir(tmp_path)  # settings(cwd-scoped)与回退目录均隔离在 tmp_path
    src = tmp_path / "src"
    src.mkdir()
    f1 = _xml(src / "1.xml", "1")
    tab._file_model.replace_paths([f1])
    tab._parse()
    _wait_parse(tab)
    tab.ui.edit_outdir.setText("")
    info_calls = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda *a, **k: info_calls.append(1) or QMessageBox.StandardButton.Ok,
    )
    tab._export()
    assert (src / "发票结果.xlsx").exists()
    assert info_calls


def test_export_reuses_last_output_dir(tab, monkeypatch, tmp_path):
    """输出框为空 → 复用上次成功导出的目录(chdir 隔离 settings)。"""
    monkeypatch.chdir(tmp_path)
    f1 = _xml(tmp_path / "1.xml", "1")
    tab._file_model.replace_paths([f1])
    tab._parse()
    _wait_parse(tab)
    out1 = tmp_path / "out1"
    tab.ui.edit_outdir.setText(str(out1))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    tab._export()
    assert (out1 / "发票结果.xlsx").exists()

    # 第二次导出清空输入框:应落回上次目录 out1,而非 "." 或源文件目录
    tab.ui.edit_outdir.setText("")
    tab._export()
    assert (out1 / "发票结果.xlsx").exists()
    assert not (tmp_path / "发票结果.xlsx").exists()


def test_export_stale_last_dir_falls_back_to_source_dir(tab, monkeypatch, tmp_path):
    """上次目录已被删除 → 回退到首个源文件所在目录。"""
    monkeypatch.chdir(tmp_path)
    from file_toolbox.common import settings

    settings.set("invoice/last_output_dir", str(tmp_path / "gone"))
    src = tmp_path / "src"
    src.mkdir()
    f1 = _xml(src / "1.xml", "1")
    tab._file_model.replace_paths([f1])
    tab._parse()
    _wait_parse(tab)
    tab.ui.edit_outdir.setText("")
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    tab._export()
    assert (src / "发票结果.xlsx").exists()


def test_export_failure_does_not_persist_outdir(tab, monkeypatch, tmp_path):
    """导出失败 → 不记住目录(下次仍按默认解析)。"""
    monkeypatch.chdir(tmp_path)
    from file_toolbox.common import settings

    f1 = _xml(tmp_path / "1.xml", "1")
    tab._file_model.replace_paths([f1])
    tab._parse()
    _wait_parse(tab)
    tab.ui.edit_outdir.setText(str(tmp_path / "bad"))
    monkeypatch.setattr(
        tab._svc, "export", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: QMessageBox.StandardButton.Ok)
    tab._export()
    assert settings.get("invoice/last_output_dir") is None


# ---------------------------------------------------------------------------
# closeEvent:解析中关闭改为延迟关闭(协作取消 + 等真实 finished 异步重关)
# ---------------------------------------------------------------------------


class _ParseWorkerStub(QThread):
    """带真实信号、未启动线程的解析 worker 桩:驱动 failed/finished 独立到达。"""

    progress = Signal(int, int)
    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.cancel_called = False

    def cancel(self) -> None:
        self.cancel_called = True


def test_close_event_defers_close_until_real_finished(tab, monkeypatch):
    """解析中关闭:协作取消后拒绝关闭;真实 finished 后释放并异步重关。

    回归:旧实现在 closeEvent 里同步 cancel + wait(3000) 后清引用——等待冻结关闭,
    且超时后清理仍可能撞上仍在运行的线程(持有 self 为 parent,进程退出可能
    崩溃/泄漏)。新契约:引用释放/重新关闭由 TaskLifecycle 在真实 finished 消费。
    """
    from unittest.mock import MagicMock

    from PySide6.QtGui import QCloseEvent

    worker = _ParseWorkerStub()
    tab._business_generation = tab._import_generation
    tab._task.track(worker)
    worker.finished.connect(tab._on_worker_finished)
    event = QCloseEvent()

    tab.closeEvent(event)

    assert worker.cancel_called, "关闭等待应请求协作取消"
    assert event.isAccepted() is False
    assert tab._parse_worker is worker, "真实 finished 前不得释放引用"

    owner = MagicMock()
    monkeypatch.setattr(tab, "window", lambda: owner)
    monkeypatch.setattr(
        "file_toolbox.gui.task_lifecycle.QTimer.singleShot",
        lambda _delay, callback: callback(),
    )
    worker.finished.emit()

    assert tab._parse_worker is None
    assert tab.ui.btn_parse.isEnabled() is True
    owner.close.assert_called_once_with()


# ---------------------------------------------------------------------------
# 重复点击防护与解析失败处理(覆盖 invoice_tab.py 第 111、144-149 行)
# ---------------------------------------------------------------------------


def test_parse_skipped_when_worker_running(tab, monkeypatch, tmp_path):
    """重复点击防护:_parse_worker 仍 running 时直接 return,不新建 worker(第 111 行)。

    _parse() 在 _files 非空时检查 _parse_worker.isRunning():为 True 则提前 return,
    不构造新 worker、不弹"请先添加发票文件"警告。注入一个 isRunning→True 的假 worker
    即可稳定触发(与 test_close_event_stops_running_parse_worker 同款手法)。
    """
    f1 = _xml(tmp_path / "1.xml", "1")
    tab._file_model.replace_paths([f1])

    class _FakeRunningWorker:
        def isRunning(self) -> bool:
            return True

    tab._business_generation = tab._import_generation
    tab._parse_worker = _FakeRunningWorker()  # type: ignore[assignment]

    warned = []
    monkeypatch.setattr(
        QMessageBox, "warning", lambda *a, **k: warned.append(1) or QMessageBox.StandardButton.Ok
    )
    constructed = []
    monkeypatch.setattr(
        "file_toolbox.gui.dialogs.invoice_tab.InvoiceParseWorker",
        lambda *a, **k: constructed.append(1),
    )

    tab._parse()

    # 没走"无文件"警告分支
    assert warned == []
    # 没新建 worker(证明提前 return,第 111 行已执行)
    assert constructed == []
    # 引用未替换(仍是注入的假 worker)
    assert isinstance(tab._parse_worker, _FakeRunningWorker)


def test_on_parse_failed_no_prior_result_disables_export(tab, monkeypatch):
    """解析失败且无先前结果:结果槽不释放线程/不恢复启动按钮,真实 finished 后恢复。"""
    warned = []
    monkeypatch.setattr(
        QMessageBox, "warning", lambda *a, **k: warned.append(1) or QMessageBox.StandardButton.Ok
    )
    worker = _ParseWorkerStub()
    tab._business_generation = tab._import_generation
    tab._task.track(worker)
    worker.failed.connect(tab._on_parse_failed)
    worker.finished.connect(tab._on_worker_finished)
    tab._result = None
    tab.ui.btn_parse.setEnabled(False)

    worker.failed.emit("解析爆炸")

    assert warned, "应弹出失败警告"
    assert tab._parse_worker is worker, "结果槽不得提前释放线程引用"
    assert tab.ui.btn_parse.isEnabled() is False, "结果槽不得恢复启动按钮"
    assert tab.ui.btn_export.isEnabled() is False  # _result is None
    assert tab.ui.lbl_status.text() == "解析失败"

    worker.finished.emit()

    assert tab._parse_worker is None
    assert tab.ui.btn_parse.isEnabled() is True


def test_on_parse_failed_with_prior_result_keeps_export(tab, monkeypatch):
    """解析失败但曾有成功结果 → btn_export 保留可导出(第 147 行,True 分支)。

    失败时按已有结果重置导出按钮:若曾解析成功(invoices 非空)则保留可导出状态,
    允许用户基于上一次成功结果导出。这是与上一条相反的 True 分支。
    """
    from file_toolbox.core.invoice.types import Invoice, ParseResult

    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    inv = Invoice(
        invoice_number="1",
        invoice_type="",
        issue_date="",
        seller_name="",
        seller_tax_id="",
        seller_addr="",
        seller_tel="",
        seller_bank="",
        seller_account="",
        buyer_name="",
        buyer_tax_id="",
        buyer_addr="",
        buyer_tel="",
        buyer_bank="",
        buyer_account="",
        amount_without_tax="",
        tax_amount="",
        amount_with_tax="",
        amount_chinese="",
        drawer="",
        remark="",
        items=[],
        source_file="a.xml",
        parse_method="xml",
    )
    tab._result = ParseResult(invoices=[inv], duplicates=[], failed=[])
    tab._business_generation = tab._import_generation
    tab._parse_worker = object()  # type: ignore[assignment]

    tab._on_parse_failed("err")

    # 保留先前可导出状态
    assert tab.ui.btn_export.isEnabled() is True
    assert tab.ui.lbl_status.text() == "解析失败"


@pytest.mark.parametrize(
    "steps, expected",
    [("ss", 1), ("ms", 1), ("sm", 2), ("mm", 2), ("ssm", 2)],
)
def test_recovered_folders_do_not_override_explicit_invoice_repetitions(
    tab, tmp_path, monkeypatch, steps, expected
):
    # 两个目录分次加入。模拟解析前第一个入口恢复到第二个目录。
    first = tmp_path / "入口"
    other = tmp_path / "月报"
    first.mkdir()
    other.mkdir()
    for folder in (first, other):
        _xml(folder / "发票.xml", "20271201")
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    for index, step in enumerate(steps):
        folder = first if index == 0 else other
        if step == "s":
            monkeypatch.setattr(
                QFileDialog, "getExistingDirectory", lambda *_, folder=folder: str(folder)
            )
            tab.ui.btn_add_folder.click()
        else:
            monkeypatch.setattr(
                QFileDialog,
                "getOpenFileNames",
                lambda *_, folder=folder: ([str(folder / "发票.xml")], ""),
            )
            tab.ui.btn_add_files.click()
        wait_page(tab)
    resolve = Path.resolve

    def reconnected(path, *args, **kwargs):
        if path.parent == first:
            path = other / path.name
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", reconnected)
    assert len(tab._files) == len(steps)
    for _ in range(2):
        tab.ui.btn_parse.click()
        wait_page(tab)
        assert len(tab._files) == len(tab._result.invoices) == expected
        assert tab._files[0] == first / "发票.xml"
        assert tab._result_batch.file_count == expected
        assert not tab._result.failed
    tab.ui.btn_clear.click()
    assert tab._files == []
    tab.close()
