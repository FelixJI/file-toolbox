"""文件转换与清理契约。模拟 COM 接口，临时文件和输出提交使用实际文件系统。"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from file_toolbox.core.batch_replace.file_converter import FileConverterService


@pytest.fixture(autouse=True)
def _reset_office_kind_evidence():
    """隔离 EngineManager 类级 kind 证据(Dispatch 成功路径现在会登记)。"""
    from file_toolbox.core.batch_pdf.engine_manager import EngineManager

    EngineManager._cached_kind_probes = None
    EngineManager._verified_kinds = {}
    yield
    EngineManager._cached_kind_probes = None
    EngineManager._verified_kinds = {}


# ---------------------------------------------------------------------------
# is_conversion_needed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,expected",
    [
        ("a.doc", True),
        ("a.DOC", True),
        ("a.xls", True),
        ("a.xlsx", False),
        ("a.docx", False),
        ("a.txt", False),
        ("a", False),
    ],
)
def test_is_conversion_needed(name: str, expected: bool):
    svc = FileConverterService()
    assert svc.is_conversion_needed(Path(name)) is expected


# ---------------------------------------------------------------------------
# Dispatch 成功登记进程内 kind 证据(P5 补齐:doc/xls 两链)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method,suffix,collection,kind",
    [
        ("convert_doc_to_docx", ".doc", "Documents", "word"),
        ("convert_xls_to_xlsx", ".xls", "Workbooks", "excel"),
    ],
)
def test_legacy_dispatch_success_records_kind_evidence(
    monkeypatch, tmp_path, method, suffix, collection, kind
):
    """旧格式转换链:MS Dispatch 成功 → 登记对应 kind/office 证据。"""
    from file_toolbox.core.batch_pdf.engine_manager import EngineManager
    from file_toolbox.core.batch_replace import file_converter

    source = tmp_path / f"synthetic{suffix}"
    source.write_bytes(b"legacy input")
    output = tmp_path / "out"
    app = MagicMock()
    getattr(app, collection).Count = 0  # dispose 的 Quit 门控
    document = getattr(app, collection).Open.return_value

    def _save(path, **_):
        Path(path).write_bytes(b"converted")

    if kind == "word":
        document.SaveAs2.side_effect = _save
    else:
        document.SaveAs.side_effect = _save
    monkeypatch.setattr(file_converter, "init_office_app", lambda _pid: app)

    converter = FileConverterService()
    try:
        success, result_path, error = getattr(converter, method)(source, output)
        assert success and not error and result_path == output
        assert EngineManager._verified_kinds == {kind: "office"}
    finally:
        converter.close(strict=True)


def test_legacy_doc_conversion_does_not_take_over_already_open_document(
    monkeypatch, tmp_path, wps_compat_mode
):
    """旧格式转换经被 WPS 接管的 Word.Application 借用的是用户的会话。

    目标文档已在其中打开时不得接管:否则会把它另存到临时路径,再不保存地关掉
    用户正在编辑的文档。Excel 路径(open_batch_workbook)本就有同样的守卫。
    """
    from file_toolbox.core.batch_replace import file_converter

    source = tmp_path / "synthetic.doc"
    source.write_bytes(b"legacy input")
    opened = MagicMock()
    opened.FullName = str(source)  # 用户在 WPS 里开着的正是目标文档
    app = MagicMock()
    app.Documents.__iter__.return_value = iter([opened])
    monkeypatch.setattr(file_converter, "init_office_app", lambda _pid: app)
    converter = FileConverterService()

    success, result, error = converter.convert_doc_to_docx(source)

    assert success is False and result == source
    assert "已在 Office 中打开" in error
    app.Documents.Open.assert_not_called()
    opened.Close.assert_not_called()
    converter.close(strict=True)


# ---------------------------------------------------------------------------
# convert_doc_to_docx / convert_xls_to_xlsx:委托点
# 用 mock 替换 _convert_legacy_format,验证 Spec 正确构造与透传。
# ---------------------------------------------------------------------------


def test_convert_doc_to_docx_delegates_with_word_spec(monkeypatch):
    """doc→docx:委托 _convert_legacy_format,Spec 用 Word.Application / .docx / fmt=16。"""
    svc = FileConverterService()
    captured: dict = {}

    def fake_convert(src, spec, output_path=None):
        captured["spec"] = spec
        captured["src"] = src
        captured["output_path"] = output_path
        return True, Path("out.docx"), ""

    monkeypatch.setattr(svc, "_convert_legacy_format", fake_convert)
    ok, out, err = svc.convert_doc_to_docx(Path("in.doc"))

    assert ok is True
    assert out == Path("out.docx")
    assert err == ""
    assert captured["src"] == Path("in.doc")
    spec = captured["spec"]
    assert spec.prog_id == "Word.Application"
    assert spec.new_suffix == ".docx"
    assert spec.file_format == 16
    assert spec.error_label == "doc→docx"
    # open_doc/save_doc 可调用且不崩
    app = MagicMock()
    spec.open_doc(app, "p")
    doc = MagicMock()
    spec.save_doc(doc, "p", 16)


def test_convert_doc_to_docx_passes_output_path(monkeypatch):
    """显式 output_path 透传给 _convert_legacy_format。"""
    svc = FileConverterService()
    captured: dict = {}

    def fake_convert(src, spec, output_path=None):
        captured["output_path"] = output_path
        return True, Path("x"), ""

    monkeypatch.setattr(svc, "_convert_legacy_format", fake_convert)
    svc.convert_doc_to_docx(Path("in.doc"), output_path=Path("custom.docx"))
    assert captured["output_path"] == Path("custom.docx")


def test_convert_xls_to_xlsx_delegates_with_excel_spec(monkeypatch):
    """xls→xlsx:Spec 用 Excel.Application / .xlsx / fmt=51。"""
    svc = FileConverterService()
    captured: dict = {}

    def fake_convert(src, spec, output_path=None):
        captured["spec"] = spec
        return True, Path("out.xlsx"), ""

    monkeypatch.setattr(svc, "_convert_legacy_format", fake_convert)
    ok, out, err = svc.convert_xls_to_xlsx(Path("in.xls"))

    assert ok is True and out == Path("out.xlsx") and err == ""
    spec = captured["spec"]
    assert spec.prog_id == "Excel.Application"
    assert spec.new_suffix == ".xlsx"
    assert spec.file_format == 51
    assert spec.error_label == "xls→xlsx"
    app = MagicMock()
    spec.open_doc(app, "p")
    wb = MagicMock()
    spec.save_doc(wb, "p", 51)


# ---------------------------------------------------------------------------
# auto_convert_if_needed:按后缀路由
# ---------------------------------------------------------------------------


def test_auto_convert_doc_routes_to_docx(monkeypatch):
    svc = FileConverterService()
    monkeypatch.setattr(svc, "convert_doc_to_docx", lambda p: (True, Path("x.docx"), ""))
    ok, out, err = svc.auto_convert_if_needed(Path("a.doc"))
    assert (ok, out, err) == (True, Path("x.docx"), "")


def test_auto_convert_xls_routes_to_xlsx(monkeypatch):
    svc = FileConverterService()
    monkeypatch.setattr(svc, "convert_xls_to_xlsx", lambda p: (True, Path("x.xlsx"), ""))
    ok, out, err = svc.auto_convert_if_needed(Path("a.xls"))
    assert (ok, out, err) == (True, Path("x.xlsx"), "")


def test_auto_convert_other_suffix_no_conversion():
    """非 .doc/.xls → 不需要转换,原路径返回成功。"""
    svc = FileConverterService()
    ok, out, err = svc.auto_convert_if_needed(Path("a.docx"))
    assert (ok, out, err) == (True, Path("a.docx"), "")


# ---------------------------------------------------------------------------
# cleanup_temp_files / close
# ---------------------------------------------------------------------------


def test_cleanup_temp_files_deletes_existing(tmp_path):
    """存在的临时文件被删除,temp_files 清空。"""
    svc = FileConverterService()
    f1 = tmp_path / "t1.docx"
    f2 = tmp_path / "t2.xlsx"
    f1.write_text("x")
    f2.write_text("y")
    svc.temp_files = [f1, f2]

    svc.cleanup_temp_files()

    assert not f1.exists()
    assert not f2.exists()
    assert svc.temp_files == []


def test_cleanup_temp_files_skips_missing(tmp_path):
    """不存在的文件不报错。"""
    svc = FileConverterService()
    missing = tmp_path / "gone.docx"
    svc.temp_files = [missing]

    svc.cleanup_temp_files()  # 不应抛异常

    assert svc.temp_files == []


def test_cleanup_temp_files_permission_error_retries(tmp_path, monkeypatch):
    """PermissionError 时重试最多 max_attempts(2)次;最终仍失败则保留待清理项,默认不抛。"""
    svc = FileConverterService()
    f = tmp_path / "locked.docx"
    f.write_text("x")
    svc.temp_files = [f]

    call_count = {"n": 0}
    real_unlink = Path.unlink

    def raising_unlink(self, *args, **kwargs):
        call_count["n"] += 1
        raise PermissionError("locked")

    monkeypatch.setattr(Path, "unlink", raising_unlink)
    svc.cleanup_temp_files()  # 不应抛

    # 2 次尝试(0 和 1,attempt < max_attempts-1=1 → 第 0 次 continue,第 1 次 break)
    assert call_count["n"] == 2
    assert svc.temp_files == [f]  # #81: 保留失败项,严格 close 不得丢失错误证据

    # 恢复并清理
    monkeypatch.setattr(Path, "unlink", real_unlink)
    f.unlink(missing_ok=True)


def test_cleanup_temp_files_generic_exception_swallowed(tmp_path, monkeypatch):
    """默认不抛非 PermissionError,但保留失败项供严格关闭报告。"""
    svc = FileConverterService()
    f = tmp_path / "bad.docx"
    f.write_text("x")
    svc.temp_files = [f]

    def raising_unlink(self, *args, **kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr(Path, "unlink", raising_unlink)
    svc.cleanup_temp_files()  # 不应抛
    assert svc.temp_files == [f]  # #81: 保留失败项,严格 close 不得丢失错误证据


def test_close_calls_cleanup(tmp_path):
    """close() 等价于 cleanup_temp_files。"""
    svc = FileConverterService()
    f = tmp_path / "t.docx"
    f.write_text("x")
    svc.temp_files = [f]

    svc.close()

    assert not f.exists()
    assert svc.temp_files == []


@pytest.fixture
def conversion(monkeypatch, tmp_path):
    from file_toolbox.core.batch_replace import file_converter

    source = tmp_path / "source.doc"
    source.write_bytes(b"original")
    output = source.with_suffix(".docx")
    app = MagicMock()
    app.Documents.Count = 0
    document = app.Documents.Open.return_value
    monkeypatch.setattr(file_converter, "init_office_app", lambda _: app)
    service = FileConverterService()
    yield service, source, output, app, document
    service.close(strict=True)


@pytest.mark.parametrize("existing", [False, True])
def test_explicit_conversion_does_not_replace_a_concurrent_output(conversion, existing):
    service, source, output, _, document = conversion
    if existing:
        output.write_bytes(b"earlier output")

    def save(path, **_):
        Path(path).write_bytes(b"converted")
        output.write_bytes(b"external change")

    document.SaveAs2.side_effect = save
    success, result, error = service.convert_doc_to_docx(source, output)
    assert not success and result == source and str(output) in error
    assert output.read_bytes() == b"external change"
    assert source.read_bytes() == b"original"
    document.Close.assert_called_once_with(False)
    service.close(strict=True)
    assert set(source.parent.iterdir()) == {source, output}


@pytest.mark.parametrize("save_fails", [False, True])
def test_conversion_closes_once_and_keeps_all_error_causes(conversion, save_fails):
    service, source, output, app, document = conversion
    output.write_bytes(b"previous")

    def save(path, **_):
        Path(path).write_bytes(b"partial")
        if save_fails:
            raise OSError("save denied")

    document.SaveAs2.side_effect = save
    document.Close.side_effect = RuntimeError("close denied")
    app.Quit.side_effect = RuntimeError("quit denied")
    success, result, error = service.convert_doc_to_docx(source, output)
    document.Close.assert_called_once_with(False)
    assert not success and result == source
    assert "close denied" in error and "quit denied" in error
    assert ("save denied" in error) is save_fails
    assert output.read_bytes() == b"previous" and source.read_bytes() == b"original"


@pytest.mark.parametrize("same_path", [True, False], ids=["same-input", "directory"])
def test_conversion_rejects_unsafe_destinations_before_opening_office(conversion, same_path):
    service, source, _, app, _ = conversion
    destination = source if same_path else source.parent
    success, result, error = service.convert_doc_to_docx(source, destination)
    assert not success and result == source and error
    app.Documents.Open.assert_not_called()
    assert source.read_bytes() == b"original"


def test_successful_preview_owns_just_its_temporary_file(conversion):
    service, source, sibling, _, document = conversion
    sibling.write_bytes(b"existing")
    document.SaveAs2.side_effect = lambda path, **_: Path(path).write_bytes(b"preview")
    success, result, error = service.convert_doc_to_docx(source)
    assert success and not error and result.read_bytes() == b"preview"
    assert result != sibling and result != source
    service.close(strict=True)
    assert not result.exists()
    assert sibling.read_bytes() == b"existing" and source.read_bytes() == b"original"


def test_empty_office_output_never_replaces_completed_file(conversion):
    service, source, output, _, _ = conversion
    output.write_bytes(b"completed")
    success, result, error = service.convert_doc_to_docx(source, output)
    assert not success and result == source and "未生成" in error
    assert output.read_bytes() == b"completed"


def test_failed_com_session_release_cannot_publish_a_conversion(conversion, monkeypatch):
    from file_toolbox.core.batch_replace import file_converter

    service, source, output, _, document = conversion
    output.write_bytes(b"previous")
    document.SaveAs2.side_effect = lambda path, **_: Path(path).write_bytes(b"converted")
    session = MagicMock()
    session.__exit__.side_effect = RuntimeError("session release failed")
    monkeypatch.setattr(file_converter, "ComSession", lambda: session)
    success, result, error = service.convert_doc_to_docx(source, output)
    assert not success and result == source and "session release failed" in error
    document.Close.assert_called_once_with(False)
    assert output.read_bytes() == b"previous"


@pytest.mark.parametrize("missing", ["Windows", "pywin32"])
def test_conversion_without_office_runtime_does_not_create_files(tmp_path, monkeypatch, missing):
    import sys
    from types import SimpleNamespace

    from file_toolbox.core.batch_replace import file_converter

    source = tmp_path / "report.doc"
    source.write_bytes(b"old")
    monkeypatch.setattr(
        file_converter,
        "sys",
        SimpleNamespace(platform="linux" if missing == "Windows" else "win32"),
    )
    if missing == "pywin32":
        monkeypatch.setitem(sys.modules, "pythoncom", None)
    start = MagicMock()
    monkeypatch.setattr(file_converter, "init_office_app", start)
    service = FileConverterService()
    ok, path, message = service.convert_doc_to_docx(source, source.with_suffix(".docx"))
    assert not ok and path == source and missing in message
    start.assert_not_called()
    assert list(tmp_path.iterdir()) == [source]


# ---------------------------------------------------------------------------
# cleanup_temp_files:解释器关闭早退分支
# cleanup_temp_files 内部 `import sys`(已缓存),故注入伪造 sys 到 sys.modules
# 使内置 import 拿到我们的桩。
# ---------------------------------------------------------------------------


def _install_fake_sys(monkeypatch, fake_sys):
    """让 `import sys` 返回 fake_sys(通过 sys.modules 注入)。"""
    import sys as real_sys

    monkeypatch.setitem(real_sys.modules, "sys", fake_sys)


def test_cleanup_temp_files_early_return_when_sys_modules_lookup_falsy(monkeypatch):
    """sys.modules.get('sys') 返回假值 → 提前 return,不清理。"""
    svc = FileConverterService()
    svc.temp_files = [Path("nope.docx")]

    fake_sys = MagicMock()
    # hasattr(sys, "modules") 为 True(MagicMock 默认有),但 modules.get("sys") 返回 None
    fake_sys.modules.get.return_value = None
    _install_fake_sys(monkeypatch, fake_sys)

    svc.cleanup_temp_files()
    # 早退 → temp_files 未被 clear
    assert svc.temp_files == [Path("nope.docx")]


def test_cleanup_temp_files_swallows_exception_in_guard(monkeypatch):
    """guard 内 sys.modules 访问抛异常 → except: return(不抛出,不清理)。"""
    svc = FileConverterService()
    svc.temp_files = [Path("nope.docx")]

    fake_sys = MagicMock()
    # hasattr(sys, "modules") 在 MagicMock 上为 True;访问 .modules 抛异常触发 except
    type(fake_sys).modules = property(lambda self: (_ for _ in ()).throw(RuntimeError("boom")))
    _install_fake_sys(monkeypatch, fake_sys)

    svc.cleanup_temp_files()  # 不应抛
    assert svc.temp_files == [Path("nope.docx")]
