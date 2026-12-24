"""发票、合表和排序必须交到用户选定的那个目录。"""

import os
from pathlib import Path

import pytest

pytest.importorskip("PySide6.QtWidgets")

from gui_model_helpers import wait_page
from PySide6.QtWidgets import QFileDialog, QMessageBox
from test_invoice_tab_coverage import _xml

from file_toolbox.common import settings
from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.gui.dialogs.excel_merge_tab import ExcelMergeTab
from file_toolbox.gui.dialogs.invoice_tab import InvoiceTab
from file_toolbox.gui.dialogs.pdf_sort_tab import PdfSortTab


@pytest.fixture(params=["invoice", "excel_merge", "pdf_sort"])
def delivery(request, app, tmp_path, monkeypatch, make_xlsx, make_text_pdf):
    monkeypatch.chdir(tmp_path)
    tool = request.param
    (tmp_path / "来件").mkdir()
    if tool == "invoice":
        page = InvoiceTab()
        source = _xml(tmp_path / "来件/单据.xml", "99990000000000000001")
        page.ui.rb_both.setChecked(True)
        run = page.ui.btn_export
    elif tool == "excel_merge":
        page = ExcelMergeTab()
        source = make_xlsx("来件/清单.xlsx", {"东区": [[740]]})
        run = page.ui.btn_merge
    else:
        page = PdfSortTab()
        source = make_text_pdf("来件/原件.pdf", ["Date: 12", "Date: 3"])
        page.ui.edit_pattern.setText(r"Date:\s*(\d+)")
        run = page.ui.btn_sort
    messages = []
    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, name, lambda _, title, message: messages.append(message))
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a: ([str(source)], ""))
    page.ui.btn_add_files.click()
    wait_page(page)
    if tool == "invoice":
        page.ui.btn_parse.click()
        wait_page(page)
    assert run.isEnabled()
    messages.clear()
    return tool, page, run, source, messages


@pytest.mark.parametrize("tail", ["\u3000", "\u00a0"])
def test_selected_folder_and_remembered_folder_are_exact(delivery, tmp_path, monkeypatch, tail):
    tool, page, run, source, messages = delivery
    original = source.read_bytes()
    adjacent, target = tmp_path / "财务", tmp_path / ("财务" + tail)
    adjacent.mkdir()
    target.mkdir()
    assert not target.samefile(adjacent)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a: str(target))
    page.ui.btn_browse.click()
    assert page.ui.edit_outdir.text() == str(target)
    assert ("全角空格" if tail == "\u3000" else "不换行空格") in page.ui.btn_check_dir.text()
    run.click()
    wait_page(page)
    assert not list(adjacent.iterdir())
    assert settings.get(tool + "/last_output_dir") == str(target)
    previous = {f: f.read_bytes() for f in target.iterdir()}
    assert len(previous) == (2 if tool == "invoice" else 1)
    assert any(str(target) in text for text in messages)
    page.ui.edit_outdir.clear()
    assert page.ui.btn_check_dir.text() == "核对去向"
    assert page._resolve_outdir() == target
    run.click()
    wait_page(page)
    assert not list(adjacent.iterdir())
    assert len(list(target.iterdir())) == len(previous) * 2
    assert all(f.read_bytes() == value for f, value in previous.items())
    assert source.read_bytes() == original
    records = JsonHistoryStore().get_records(tool)
    assert len(records) == 2
    for record in records:
        data = record["data"]
        paths = [data["output"]] if tool == "excel_merge" else data["outputs"]
        assert paths and all(str(Path(f).parent) == str(target) for f in paths)


def test_missing_saved_directory_does_not_choose_trimmed_neighbor(delivery, tmp_path):
    tool, page, _, source, _ = delivery
    other = tmp_path / "财务"
    other.mkdir()
    settings.set(tool + "/last_output_dir", str(other) + "\u3000")
    assert page._resolve_outdir() == source.parent
    page.ui.edit_outdir.setText(" 新收件处")
    assert page._resolve_outdir() == Path(" 新收件处")


@pytest.mark.parametrize("text", [" \t\u3000", "财务 ", "财务."])
def test_unclear_folder_is_not_a_request_for_the_default(delivery, tmp_path, text):
    if text.strip() and os.name != "nt":
        pytest.skip("Windows 会将普通路径末尾的半角空格或句点解释为相邻目录")
    tool, page, run, source, messages = delivery
    original = source.read_bytes()
    last = tmp_path / "财务"
    last.mkdir()
    settings.set(tool + "/last_output_dir", str(last))
    page.ui.edit_outdir.setText(text)
    run.click()
    wait_page(page)
    assert not list(last.iterdir())
    assert list(source.parent.iterdir()) == [source] and source.read_bytes() == original
    assert settings.get(tool + "/last_output_dir") == str(last)
    assert not JsonHistoryStore().get_records(tool)
    assert messages and "目录" in messages[-1] and "浏览" in messages[-1]


def test_check_destination_before_writing_uses_same_fallback(delivery, tmp_path):
    tool, page, _, source, messages = delivery
    last = tmp_path / "签批\u3000"
    last.mkdir()
    settings.set(tool + "/last_output_dir", str(last))
    page.ui.btn_check_dir.click()
    assert "上次" in messages[-1] and str(last) in messages[-1] and "全角空格" in messages[-1]
    last.rename("归档")
    page.ui.btn_check_dir.click()
    assert "首个" in messages[-1] and str(source.parent) in messages[-1]
    page.ui.edit_outdir.setText("自选\u00a0")
    page.ui.btn_check_dir.click()
    assert str(tmp_path / "自选\u00a0") in messages[-1] and "不换行空格" in messages[-1]
    assert not Path("自选\u00a0").exists()
    assert settings.get(tool + "/last_output_dir") == str(last)
    assert not JsonHistoryStore().get_records(tool)


def test_last_success_in_relative_folder_is_not_relative_to_the_next_session(
    delivery, tmp_path, monkeypatch
):
    from file_toolbox.common.paths import GuiDataRootPolicy, use_data_root_policy

    tool, page, run, _, _ = delivery
    target = tmp_path / "交接"
    target.mkdir()
    other = tmp_path / "下个月"
    (other / "交接").mkdir(parents=True)
    with use_data_root_policy(GuiDataRootPolicy(tmp_path / "设置")):
        page.ui.edit_outdir.setText("交接")
        run.click()
        wait_page(page)
        assert list(target.iterdir())
        page.ui.edit_outdir.clear()
        monkeypatch.chdir(other)
        assert page._resolve_outdir().samefile(target)
        assert settings.get(tool + "/last_output_dir") == str(target)
        assert not list((other / "交接").iterdir())
        record = page._history.get_records(tool)[0]["data"]
        paths = [record["output"]] if tool == "excel_merge" else record["outputs"]
        assert paths and all(Path(name).parent == target for name in paths)
        assert all(Path(name).is_file() for name in paths)


@pytest.mark.parametrize("reopened", [True, False])
def test_previous_relative_folder_must_be_chosen_again(delivery, tmp_path, monkeypatch, reopened):
    from file_toolbox.common.paths import GuiDataRootPolicy, use_data_root_policy

    with use_data_root_policy(GuiDataRootPolicy(tmp_path / "设置")):
        _reselect_previous_folder(delivery, tmp_path, monkeypatch, reopened)


def _reselect_previous_folder(delivery, tmp_path, monkeypatch, reopened):
    tool, page, run, source, messages = delivery
    original = source.read_bytes()
    previous = tmp_path / "交接"
    previous.mkdir()
    settings.set(tool + "/last_output_dir", "交接")
    if reopened:
        other = tmp_path / "下月"
        other.mkdir()
        monkeypatch.chdir(other)
        assert not Path("交接").exists()
    run.click()
    wait_page(page)
    assert messages and "相对目录" in messages[-1] and "浏览" in messages[-1]
    assert not list(previous.iterdir()) and list(source.parent.iterdir()) == [source]
    assert not page._history.get_records(tool)
    assert settings.get(tool + "/last_output_dir") == "交接"
    target = tmp_path / "本月交接"
    target.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a: str(target))
    page.ui.btn_browse.click()
    run.click()
    wait_page(page)
    assert not list(previous.iterdir())
    assert len(list(target.iterdir())) == (2 if tool == "invoice" else 1)
    assert settings.get(tool + "/last_output_dir") == str(target)
    assert len(page._history.get_records(tool)) == 1
    assert source.read_bytes() == original


@pytest.mark.parametrize("reason", ["legacy", "locked", "unavailable", "disconnected"])
def test_uncertain_saved_location_requires_manual_destination(
    delivery, tmp_path, monkeypatch, reason
):
    import errno
    import sys

    tool, page, run, source, messages = delivery
    key = tool + "/last_output_dir"
    saved = tmp_path / "财务"
    saved.mkdir()
    existing = saved / "旧件.txt"
    existing.write_bytes(b"sent")
    old = str(saved)
    if reason == "legacy":
        old += "." if os.name == "nt" else "\0"
    settings.set(key, old)
    failed = []
    read = settings.get

    def locked(name, default=None):
        if name == key:
            raise TimeoutError("等待偏好锁超时")
        return read(name, default)

    inspect = Path.stat

    def unavailable(path, *args, **kwargs):
        if path == saved:
            if reason == "disconnected":
                raise FileNotFoundError(errno.ENOENT, "目录不可达", str(path), 3)
            if os.name == "nt":
                raise OSError(errno.EIO, "驱动器未就绪", str(path), 21)
            raise OSError(errno.ELOOP, "不能访问目录", str(path))
        if reason == "disconnected" and path == Path(saved.anchor):
            raise FileNotFoundError(errno.ENOENT, "卷不可达", str(path), 3)
        return inspect(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sys, "excepthook", lambda _t, value, _tb: failed.append(value))
        if reason in {"unavailable", "disconnected"}:
            patch.setattr(Path, "stat", unavailable)
        if reason == "locked":
            patch.setattr(settings, "get", locked)
        page.ui.btn_check_dir.click()
        run.click()
        wait_page(page)
        assert not failed
        assert len(messages) == 2 and all("浏览" in message for message in messages)
        assert not page._history.get_records(tool)
        assert list(source.parent.iterdir()) == [source]
        assert read(key) == old
        target = tmp_path / "本次交接"
        target.mkdir()
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a: str(target))
        page.ui.btn_browse.click()
        run.click()
        wait_page(page)
    assert len(list(target.iterdir())) == (2 if tool == "invoice" else 1)
    assert not failed and read(key) == str(target)
    assert list(saved.iterdir()) == [existing] and existing.read_bytes() == b"sent"


def test_many_pdfs_can_be_sent_to_current_folder_named_like_a_pdf(
    app, tmp_path, monkeypatch, make_text_pdf
):
    target = tmp_path / "归档.pdf"
    target.mkdir()
    monkeypatch.chdir(target)
    sources = [make_text_pdf(f"{index}.pdf", ["Date: 12", "Date: 3"]) for index in range(2)]
    original = [path.read_bytes() for path in sources]
    page = PdfSortTab()
    messages = []
    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, name, lambda _, title, message: messages.append(message))
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a: (list(map(str, sources)), ""))
    page.ui.btn_add_files.click()
    wait_page(page)
    page.ui.edit_pattern.setText(r"Date:\s*(\d+)")
    page.ui.edit_outdir.setText(".")
    page.ui.btn_sort.click()
    wait_page(page)
    assert sorted(p.name for p in target.glob("*.pdf")) == ["0_排序.pdf", "1_排序.pdf"], messages
    assert [path.read_bytes() for path in sources] == original
    record = page._history.get_records("pdf_sort")[0]
    assert {Path(p) for p in record["data"]["outputs"]} == set(target.glob("*.pdf"))
    assert settings.get("pdf_sort/last_output_dir") == str(target)
