"""文档整理 GUI 复核测试的共享样板：可控预览 worker 替身、临时 DOCX/PDF 与扫描流程。"""

from __future__ import annotations

import time
import zipfile
from xml.sax.saxutils import escape

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QMessageBox

from file_toolbox.core.document_batch.extraction import ExtractedText, ExtractionInfo, TextBlock
from file_toolbox.gui.dialogs import document_batch_tab
from file_toolbox.gui.dialogs.document_batch_tab import DocumentBatchTab
from file_toolbox.gui.workers.document_batch_worker import DocumentBatchWorker

TEXT = "Supplier shall respond within 24 hours; fee USD 500 per day at 15%."
_W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


class FakePreview(QObject):
    """不跑线程的预览替身：结果由测试按任意顺序手动触发，用于乱序回传。"""

    started: list[FakePreview] = []

    finished_ok = Signal(object)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, job, parent=None) -> None:
        super().__init__(parent)
        self.job = job
        self.cancelled = False
        FakePreview.started.append(self)

    def start(self) -> None:
        pass

    def cancel(self) -> None:
        self.cancelled = True

    def complete(self, payload: object) -> None:
        """像真实线程一样：先回结果，再结束；结束前页面不会启动新的读取。"""
        if isinstance(payload, str) and payload.startswith("fail:"):
            self.failed.emit(payload[5:])
        else:
            self.finished_ok.emit(payload)
        self.finished.emit()


def install_fake_preview(monkeypatch) -> list[FakePreview]:
    FakePreview.started = []
    monkeypatch.setattr(document_batch_tab, "PreviewWorker", FakePreview)
    return FakePreview.started


def extracted(text: str) -> ExtractedText:
    return ExtractedText(
        ExtractionInfo("fake", "full", "complete", (), 1), (TextBlock("body", text),)
    )


def quiet_boxes(monkeypatch) -> list[str]:
    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    for name in ("warning", "information", "critical"):
        monkeypatch.setattr(
            QMessageBox, name, lambda parent, title, text, *a, **k: shown.append(f"{title}|{text}")
        )
    return shown


def make_tab(monkeypatch, tmp_path) -> DocumentBatchTab:
    monkeypatch.chdir(tmp_path)
    tab = DocumentBatchTab()
    tab.lst_roots.addItem(f"r={tmp_path / 'src'}")
    tab.edt_export.setText(str(tmp_path / "out"))
    return tab


def settle(app: QApplication, tab: DocumentBatchTab) -> None:
    worker = tab._worker
    assert isinstance(worker, DocumentBatchWorker), "页面没有启动 worker"
    assert worker.wait(20_000), "worker 未在 20s 内结束"
    app.processEvents()
    app.processEvents()
    assert tab._worker is None and not tab._task.busy


def scan(app, tab) -> None:
    tab.btn_scan.click()
    settle(app, tab)


def wait_preview(app: QApplication, tab: DocumentBatchTab) -> None:
    """等真实预览线程结束并把 finished 消费掉。"""
    worker = tab._preview_worker
    assert worker is None or worker.wait(20_000)
    deadline = time.monotonic() + 5
    while tab._preview_worker is not None and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert tab._preview_worker is None


def row_of(tab: DocumentBatchTab, name: str) -> int:
    return next(row for row, source in tab._rows.items() if source.relative_path == name)


def write_texts(source) -> None:
    source.mkdir()
    (source / "合同_V1.txt").write_text(TEXT, encoding="utf-8")
    (source / "合同_V2.txt").write_text(
        TEXT.replace("24", "36").replace("500", "700"), encoding="utf-8"
    )
    (source / "独立.txt").write_text("与其他材料无关的独立内容。", encoding="utf-8")


def write_docx(path, text: str) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        body = f"<w:p><w:r><w:t>{escape(text)}</w:t></w:r></w:p>"
        archive.writestr(
            "word/document.xml", f"<w:document {_W}><w:body>{body}</w:body></w:document>"
        )


def write_pdf(path, text: str) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=250, height=250)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 10 Tf 10 100 Td (" + text.encode("ascii") + b") Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.write(path)
