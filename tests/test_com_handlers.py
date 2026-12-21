"""Word/Excel handler 的 COM 资源清理契约测试(Task142 冻结接口)。

聚焦控制流边界(不模拟 Find/Replace 深链式调用):
- read_content: DispatchEx 失败不再吞掉返回空串伪装零匹配——记录日志后原样传播,
  由 preview_replace 逐文件 except 呈现 ❌;COM 配对(CoUninitialize)仍完成。
- read_content 成功且空内容: 仍返回空串(不变)。
- read_content finally: 文档 Close 失败不阻断后续清理——仍 dispose(Quit)且
  同线程 CoUninitialize。
- batch_replace: 空文件列表直接返回零结果(不初始化 COM/不 Dispatch);
  COM 初始化/Dispatch 失败 → 错误入 errors 并返回(不崩)。

mock pythoncom/win32com.client 模块级函数。本机 Windows(pywin32 已装)与
CI Windows runner 上 import 这些模块成功;真 DispatchEx/CoInitialize 被替换为
mock。handler 构造已无参(Task142 删除 PID 回调注入);Quit 断言依赖显式
Documents/Workbooks.Count = 0 假件——dispose_office_app 只 Quit 空集合的
专属应用,不再无条件 Quit。
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from file_toolbox.core.batch_replace.handlers.excel_handler import ExcelHandler
from file_toolbox.core.batch_replace.handlers.word_handler import WordHandler


@pytest.fixture(autouse=True)
def _reset_office_kind_evidence():
    """隔离 EngineManager 类级 kind 证据(Dispatch 成功路径现在会登记)。"""
    from file_toolbox.core.batch_pdf.engine_manager import EngineManager

    EngineManager._cached_kind_probes = None
    EngineManager._verified_kinds = {}
    yield
    EngineManager._cached_kind_probes = None
    EngineManager._verified_kinds = {}


@pytest.fixture
def word_handler() -> WordHandler:
    return WordHandler()


@pytest.fixture
def excel_handler() -> ExcelHandler:
    return ExcelHandler()


def _fake_owned_app(collection: str) -> MagicMock:
    """构造专属应用假件:集合为空(Count=0),满足 dispose 的 Quit 门控。"""
    app = MagicMock()
    getattr(app, collection).Count = 0
    return app


# ===========================================================================
# Dispatch 成功登记进程内 kind 证据(P5 补齐:预览/替换两链)
# ===========================================================================


def test_word_read_content_success_records_kind_evidence(word_handler, monkeypatch, tmp_path):
    """预览读取链:Word Dispatch 成功 → 登记 word/office 证据。"""
    from file_toolbox.core.batch_pdf.engine_manager import EngineManager
    from file_toolbox.core.batch_replace.handlers import word_handler as module

    f = tmp_path / "a.docx"
    f.write_bytes(b"fake")
    app = _fake_owned_app("Documents")
    monkeypatch.setattr(module, "init_office_app", lambda _pid: app)
    monkeypatch.setattr(module, "open_office_document", lambda *a, **k: MagicMock())
    monkeypatch.setattr(word_handler, "_extract_all_text", lambda _doc: "content")

    assert word_handler.read_content(f) == "content"
    assert EngineManager._verified_kinds == {"word": "office"}


def test_word_batch_replace_success_records_kind_evidence(word_handler, monkeypatch, tmp_path):
    """替换执行链:Word Dispatch 成功即登记证据(与匹配结果无关)。"""
    from file_toolbox.core.batch_pdf.engine_manager import EngineManager
    from file_toolbox.core.batch_replace.handlers import word_handler as module

    f = tmp_path / "a.docx"
    f.write_bytes(b"fake")
    app = _fake_owned_app("Documents")
    monkeypatch.setattr(module, "init_office_app", lambda _pid: app)
    monkeypatch.setattr(module, "open_office_document", lambda *a, **k: MagicMock())
    monkeypatch.setattr(word_handler, "_extract_all_text", lambda _doc: "no match here")

    result = word_handler.batch_replace(
        [f], [{"type": "simple_replace", "params": {"find": "zzz", "replace": "x"}}]
    )
    assert result["errors"] == []
    assert EngineManager._verified_kinds == {"word": "office"}


def test_excel_read_content_success_records_kind_evidence(excel_handler, monkeypatch, tmp_path):
    """预览读取链:Excel Dispatch 成功 → 登记 excel/office 证据。"""
    from file_toolbox.core.batch_pdf.engine_manager import EngineManager
    from file_toolbox.core.batch_replace.handlers import excel_handler as module

    f = tmp_path / "a.xlsx"
    f.write_bytes(b"fake")
    app = _fake_owned_app("Workbooks")
    wb = MagicMock()
    wb.Worksheets = []  # 空表:无匹配,Dispatch 仍成功
    monkeypatch.setattr(module, "init_office_app", lambda _pid: app)
    monkeypatch.setattr(module, "open_batch_workbook", lambda *a, **k: wb)

    assert excel_handler.read_content(f) == ""
    assert EngineManager._verified_kinds == {"excel": "office"}


def test_excel_batch_replace_success_records_kind_evidence(excel_handler, monkeypatch, tmp_path):
    """替换执行链:Excel Dispatch 成功即登记证据(与匹配结果无关)。"""
    from file_toolbox.core.batch_pdf.engine_manager import EngineManager
    from file_toolbox.core.batch_replace.handlers import excel_handler as module

    f = tmp_path / "a.xlsx"
    f.write_bytes(b"fake")
    app = _fake_owned_app("Workbooks")
    wb = MagicMock()
    wb.Worksheets = []
    monkeypatch.setattr(module, "init_office_app", lambda _pid: app)
    monkeypatch.setattr(module, "open_batch_workbook", lambda *a, **k: wb)

    result = excel_handler.batch_replace(
        [f], [{"type": "simple_replace", "params": {"find": "zzz", "replace": "x"}}]
    )
    assert result["errors"] == []
    assert EngineManager._verified_kinds == {"excel": "office"}


def _stub_com_modules(
    monkeypatch, *, co_init_raises=False, dispatch_returns=None, dispatch_raises=None
):
    """替换 pythoncom 与 win32com.client 的关键函数。

    - co_init_raises: CoInitialize 抛异常(模拟无 COM 环境;新 ComSession 语义下
      该失败会传播,由 handler 记入 errors)
    - dispatch_returns: DispatchEx 返回的 mock app(成功路径)
    - dispatch_raises: DispatchEx 抛异常
    """
    from file_toolbox.common import office_session as pythoncom

    if co_init_raises:
        monkeypatch.setattr(
            pythoncom, "_initialize_com", lambda: (_ for _ in ()).throw(RuntimeError("no com"))
        )
    co_uninit = MagicMock()
    monkeypatch.setattr(pythoncom, "_uninitialize_com", co_uninit)

    import win32com.client

    if dispatch_raises is not None:
        monkeypatch.setattr(
            win32com.client, "DispatchEx", lambda *a, **k: (_ for _ in ()).throw(dispatch_raises)
        )
    elif dispatch_returns is not None:
        monkeypatch.setattr(win32com.client, "DispatchEx", lambda *a, **k: dispatch_returns)

    return co_uninit


# ===========================================================================
# read_content
# ===========================================================================


def test_word_read_content_propagates_dispatch_failure(word_handler, monkeypatch, tmp_path):
    """DispatchEx 失败 → 异常原样传播(不再吞掉返 ""伪装零匹配),COM 配对仍完成。"""
    f = tmp_path / "a.docx"
    f.write_bytes(b"fake")
    co_uninit = _stub_com_modules(monkeypatch, dispatch_raises=RuntimeError("dispatch boom"))

    with pytest.raises(RuntimeError, match="dispatch boom"):
        word_handler.read_content(f)

    # 清理配对不受影响:CoInitialize 成功过,CoUninitialize 仍被调一次
    co_uninit.assert_called_once()


def test_word_read_content_returns_empty_string_for_empty_document(
    word_handler, monkeypatch, tmp_path
):
    """成功路径但文档无内容 → 仍返回空串(空内容语义不变,与错误传播区分)。"""
    f = tmp_path / "a.docx"
    f.write_bytes(b"fake")
    doc = MagicMock()
    doc.Content.Text = ""  # 空正文(mock 集合默认为空,headers/shapes 无文本)
    app = _fake_owned_app("Documents")
    app.Documents.Open.return_value = doc
    _stub_com_modules(monkeypatch, dispatch_returns=app)

    assert word_handler.read_content(f) == ""
    # 控制流契约:Open 被调用、Close 文档、空集合时 Quit(经 dispose)
    app.Documents.Open.assert_called_once()
    doc.Close.assert_called_once_with(False)
    app.Quit.assert_called_once()


def test_word_read_content_close_failure_still_disposes_and_uninitializes(
    word_handler, monkeypatch, tmp_path
):
    """文档 Close 失败 → 仍先 dispose(Quit)、同线程 CoUninitialize,失败本身不吞掉。

    finally 链保证清理顺序:Close 抛错不阻断 dispose/COM 配对,但错误照常传播,
    由上层预览呈现(不得伪装成空内容/零匹配)。
    """
    f = tmp_path / "a.docx"
    f.write_bytes(b"fake")
    doc = MagicMock()
    doc.Content.Text = "hello"
    doc.Close.side_effect = RuntimeError("close boom")
    app = _fake_owned_app("Documents")
    app.Documents.Open.return_value = doc
    co_uninit = _stub_com_modules(monkeypatch, dispatch_returns=app)

    with pytest.raises(RuntimeError, match="close boom"):
        word_handler.read_content(f)

    # Close 失败不阻断清理链:Quit 与 CoUninitialize 均已完成
    app.Quit.assert_called_once()
    co_uninit.assert_called_once()


# ===========================================================================
# batch_replace: 控制流边界(不进 Find/Replace 深链式)
# ===========================================================================


def test_word_batch_replace_empty_files_no_com(word_handler, monkeypatch):
    """空文件列表 → 直接返回零结果 dict,不触发 CoInitialize/DispatchEx。"""
    co_init = MagicMock()
    from file_toolbox.common import office_session as pythoncom

    monkeypatch.setattr(pythoncom, "_initialize_com", co_init)
    import win32com.client

    dispatch_ex = MagicMock()
    monkeypatch.setattr(win32com.client, "DispatchEx", dispatch_ex)

    result = word_handler.batch_replace([], [])
    assert result == {"success_count": 0, "total_replacements": 0, "errors": []}
    co_init.assert_not_called()
    dispatch_ex.assert_not_called()


def test_word_batch_replace_coinit_failure_records_error(word_handler, monkeypatch, tmp_path):
    """CoInitialize 失败 → 错误入 errors 并返回(不崩,不带出异常)。"""
    f = tmp_path / "a.docx"
    f.write_bytes(b"fake")
    _stub_com_modules(monkeypatch, co_init_raises=True)

    result = word_handler.batch_replace([f], [{"type": "simple_replace", "params": {"find": "x"}}])
    assert result["success_count"] == 0
    assert result["errors"], "COM 初始化失败必须记入 errors 而不是静默"
    assert any("no com" in e for e in result["errors"])


def test_word_batch_replace_dispatch_failure_records_error(word_handler, monkeypatch, tmp_path):
    """DispatchEx 失败 → 错误入 errors;CoInitialize 已成功故 CoUninitialize 仍配对。"""
    f = tmp_path / "a.docx"
    f.write_bytes(b"fake")
    co_uninit = _stub_com_modules(monkeypatch, dispatch_raises=RuntimeError("no office"))

    result = word_handler.batch_replace([f], [{"type": "simple_replace", "params": {"find": "x"}}])
    assert result["success_count"] == 0
    assert result["errors"], "应用启动失败必须记入 errors"
    assert any("no office" in e for e in result["errors"])
    # CoInit 成功,Dispatch 失败后 COM 会话仍配对退出
    co_uninit.assert_called_once()


# ===========================================================================
# ExcelHandler:同样的边界契约
# ===========================================================================


def test_excel_read_content_propagates_dispatch_failure(excel_handler, monkeypatch, tmp_path):
    """Excel read_content:DispatchEx 失败 → 异常原样传播(不吞掉返 ""),配对仍完成。"""
    f = tmp_path / "a.xlsx"
    f.write_bytes(b"fake")
    co_uninit = _stub_com_modules(monkeypatch, dispatch_raises=RuntimeError("dispatch boom"))

    with pytest.raises(RuntimeError, match="dispatch boom"):
        excel_handler.read_content(f)

    co_uninit.assert_called_once()


def test_excel_read_content_returns_text_on_success(excel_handler, monkeypatch, tmp_path):
    """Excel read_content 成功路径:遍历 Worksheets → UsedRange.Value 拼接文本。

    覆盖三种 values 形态:tuple-of-tuples / 单层 tuple(行非 tuple) / 非 tuple 标量。
    """
    f = tmp_path / "a.xlsx"
    f.write_bytes(b"fake")

    # 构造三张表,分别触发三个分支
    sheet_grid = MagicMock()
    sheet_grid.UsedRange.Value = (("a", "b"), ("c", None))  # tuple-of-tuples

    single_row = MagicMock()
    single_row.UsedRange.Value = ("scalar_row",)  # 行非 tuple → elif 分支

    scalar_sheet = MagicMock()
    scalar_sheet.UsedRange.Value = "one_string"  # 非 tuple → else 分支

    app = _fake_owned_app("Workbooks")
    wb = app.Workbooks.Open.return_value
    wb.Worksheets = [sheet_grid, single_row, scalar_sheet]
    _stub_com_modules(monkeypatch, dispatch_returns=app)

    result = excel_handler.read_content(f)
    # tuple-of-tuples: a,b,c(None 跳过); 单层: scalar_row; 标量: one_string
    assert "a" in result and "b" in result and "c" in result
    assert "scalar_row" in result
    assert "one_string" in result
    # 资源清理契约:Close 工作簿(不保存),空集合时 Quit
    app.Workbooks.Open.assert_called_once()
    wb.Close.assert_called_once_with(False)
    app.Quit.assert_called_once()


def test_excel_read_content_empty_used_range(excel_handler, monkeypatch, tmp_path):
    """UsedRange 为 None → 跳过该表,返回空串(不崩)。"""
    f = tmp_path / "a.xlsx"
    f.write_bytes(b"fake")

    sheet = MagicMock()
    sheet.UsedRange = None  # 空 → if used_range is not None 跳过
    app = _fake_owned_app("Workbooks")
    app.Workbooks.Open.return_value.Worksheets = [sheet]
    _stub_com_modules(monkeypatch, dispatch_returns=app)

    assert excel_handler.read_content(f) == ""


@pytest.mark.parametrize("preview", [True, False], ids=["preview", "batch-preflight"])
def test_excel_releases_sheet_and_range_before_workbook_close(
    excel_handler, monkeypatch, tmp_path, preview
):
    import weakref

    from file_toolbox.core.batch_replace.handlers import excel_handler as module

    children = []

    class Range:
        Value = "cell text"

    class Sheet:
        @property
        def UsedRange(self):
            used = Range()
            children.append(weakref.ref(used))
            return used

    class Workbook:
        @property
        def Worksheets(self):
            sheet = Sheet()
            children.append(weakref.ref(sheet))
            return [sheet]

        def Close(self, save):
            assert children and all(ref() is None for ref in children)

    monkeypatch.setattr(module, "init_office_app", lambda _: _fake_owned_app("Workbooks"))
    monkeypatch.setattr(module, "open_batch_workbook", lambda *args, **kwargs: Workbook())
    path = tmp_path / "report.xlsx"
    if preview:
        assert excel_handler.read_content(path) == "cell text"
    else:
        result = excel_handler.batch_replace(
            [path], [{"type": "simple_replace", "params": {"find": "absent", "replace": "new"}}]
        )
        assert result == {"success_count": 0, "total_replacements": 0, "errors": []}


def test_excel_read_content_none_values(excel_handler, monkeypatch, tmp_path):
    """UsedRange.Value 为 None → 跳过,返回空串。"""
    f = tmp_path / "a.xlsx"
    f.write_bytes(b"fake")

    sheet = MagicMock()
    sheet.UsedRange.Value = None  # values None → if values is not None 跳过
    app = _fake_owned_app("Workbooks")
    app.Workbooks.Open.return_value.Worksheets = [sheet]
    _stub_com_modules(monkeypatch, dispatch_returns=app)

    assert excel_handler.read_content(f) == ""


def test_excel_batch_replace_empty_files_no_com(excel_handler, monkeypatch):
    """Excel batch_replace:空文件列表 → 零结果,不初始化 COM。"""
    from file_toolbox.common import office_session as pythoncom

    co_init = MagicMock()
    monkeypatch.setattr(pythoncom, "_initialize_com", co_init)

    result = excel_handler.batch_replace([], [])
    assert result == {"success_count": 0, "total_replacements": 0, "errors": []}
    co_init.assert_not_called()


def test_excel_batch_replace_coinit_failure_records_error(excel_handler, monkeypatch, tmp_path):
    """Excel batch_replace:CoInitialize 失败 → 错误入 errors。"""
    f = tmp_path / "a.xlsx"
    f.write_bytes(b"fake")
    _stub_com_modules(monkeypatch, co_init_raises=True)

    result = excel_handler.batch_replace([f], [{"type": "simple_replace", "params": {"find": "x"}}])
    assert result["success_count"] == 0
    assert result["errors"], "COM 初始化失败必须记入 errors 而不是静默"
    assert any("no com" in e for e in result["errors"])


@pytest.mark.parametrize(
    ("handler_fixture", "suffix"),
    [("word_handler", ".docx"), ("excel_handler", ".xlsx")],
)
def test_batch_replace_leaves_wps_bound_session_untouched(
    handler_fixture, suffix, request, monkeypatch, tmp_path, wps_compat_mode
):
    """WPS 兼容模式接管 Word/Excel.Application 后,批量替换借用的是 WPS 会话。

    该会话收尾不 Quit、会留给用户:不得改它的全局属性。旧实现无条件写
    ScreenUpdating=False 且不恢复(靠 Quit 兜底),用户的 WPS 之后不再重绘。
    """
    handler = request.getfixturevalue(handler_fixture)
    app = MagicMock()
    app.Visible = True
    app.ScreenUpdating = True
    _stub_com_modules(monkeypatch, dispatch_returns=app)
    # 入口前的取消预检查返回 False,进入文件循环后立刻取消:建会话后不处理任何文档
    cancel_answers = iter([False, True])

    result = handler.batch_replace(
        [tmp_path / f"a{suffix}"], [], cancel_check=lambda: next(cancel_answers, True)
    )

    assert result["errors"] == []
    assert app.ScreenUpdating is True, "借用的 WPS 会话不得关闭屏幕刷新"
    assert app.Visible is True, "借用的 WPS 会话不得隐藏窗口"
    app.Quit.assert_not_called()


@pytest.fixture(params=["word", "excel"])
def legacy_upgrade(request, monkeypatch):
    """Use real batch entry points and stand in for the Office document adapter."""
    if request.param == "word":
        handler = WordHandler()
        app = _fake_owned_app("Documents")
        open_document = app.Documents.Open
        document = open_document.return_value
        document.Content.Text = "old"
        document.Content.End = 3
        document.Content.Find.Execute.return_value = True
        suffixes = (".doc", ".docx")
        save_as = document.SaveAs2
    else:
        handler = ExcelHandler()
        app = _fake_owned_app("Workbooks")
        open_document = app.Workbooks.Open
        document = open_document.return_value
        sheet = MagicMock()
        sheet.UsedRange.Value = "old"
        sheet.UsedRange.HasFormula = False
        document.Worksheets = [sheet]
        suffixes = (".xls", ".xlsx")
        save_as = document.SaveAs
    _stub_com_modules(monkeypatch, dispatch_returns=app)
    return handler, document, save_as, suffixes, open_document


UPGRADE_OPERATIONS = [{"type": "simple_replace", "params": {"find": "old", "replace": "new"}}]


@pytest.mark.parametrize("after_save", [False, True], ids=["preflight", "saved"])
def test_office_close_failure_is_reported_once_without_losing_saved_counts(
    tmp_path, legacy_upgrade, after_save
):
    handler, document, _, (_, suffix), _ = legacy_upgrade
    path = tmp_path / f"source{suffix}"
    path.write_bytes(b"old")
    failure = RuntimeError("close denied")
    document.Close.side_effect = [None, failure] if after_save else failure

    result = handler.batch_replace([path], UPGRADE_OPERATIONS)

    assert document.Close.call_count == 1 + int(after_save)
    assert document.Save.call_count == int(after_save)
    assert result["success_count"] == result["total_replacements"] == int(after_save)
    assert len(result["errors"]) == 1
    assert str(path) in result["errors"][0] and "close denied" in result["errors"][0]


@pytest.mark.parametrize("when", ["queue", "preflight"])
def test_office_does_not_write_an_external_edit_after_backup(
    tmp_path, monkeypatch, legacy_upgrade, when
):
    from file_toolbox.core.batch_replace.service import ContentReplaceService

    _, document, _, (_, suffix), opened = legacy_upgrade
    first, other = (tmp_path / f"{name}{suffix}" for name in ("first", "other"))
    for path in (first, other):
        path.write_bytes(b"old")
    service = ContentReplaceService()
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    monkeypatch.setattr(service, "_backup_dir", backup_dir)

    def external_edit(*args):
        other.write_bytes(b"outside new edit")

    if when == "queue":
        document.Save.side_effect = external_edit
    else:
        document.Close.side_effect = lambda *_: external_edit() if opened.call_count == 3 else None

    result = service.execute_replace([first, other], UPGRADE_OPERATIONS)

    assert result[:2] == (1, 1)
    assert len(result[2]) == 1
    assert str(other) in result[2][0] and "重新预览" in result[2][0]
    assert other.read_bytes() == b"outside new edit"
    document.Save.assert_called_once_with()
    assert opened.call_count == (2 if when == "queue" else 3)
    assert [b.read_bytes() for b in backup_dir.iterdir()] == [b"old", b"old"]


@pytest.mark.parametrize(
    ("operation", "upgrade", "field"),
    [
        (UPGRADE_OPERATIONS[0], False, "LeftHeader"),
        (
            {"type": "regex_replace", "params": {"pattern": "old", "replace": "new"}},
            True,
            "RightFooter",
        ),
    ],
)
def test_excel_discards_document_when_header_write_fails(
    tmp_path, monkeypatch, excel_handler, operation, upgrade, field
):
    from unittest.mock import PropertyMock

    from file_toolbox.core.batch_replace.handlers import excel_handler as module

    source = tmp_path / "report.xls"
    source.write_bytes(b"original")
    app = _fake_owned_app("Workbooks")
    preview, writable = MagicMock(), MagicMock()
    preview_sheet, sheet = MagicMock(), MagicMock()
    preview_sheet.UsedRange.Value = "old"
    preview.Worksheets = [preview_sheet]
    writable.Worksheets = [sheet]
    sheet.UsedRange.HasFormula = False
    sheet.UsedRange.Value = "old"
    sheet.UsedRange.Rows.Count = sheet.UsedRange.Columns.Count = 1
    sheet.UsedRange.Cells.return_value.HasFormula = False
    sheet.UsedRange.Cells.return_value.Value = "old"
    for part in ("Left", "Center", "Right"):
        for kind in ("Header", "Footer"):
            setattr(sheet.PageSetup, part + kind, "")
    rejected = PropertyMock(side_effect=["old", RuntimeError("Excel 1004")])
    monkeypatch.setattr(type(sheet.PageSetup), field, rejected, raising=False)
    monkeypatch.setattr(module, "init_office_app", lambda _: app)
    monkeypatch.setattr(module, "open_batch_workbook", MagicMock(side_effect=[preview, writable]))

    result = excel_handler.batch_replace([source], [operation], upgrade_format=upgrade)

    assert result["success_count"] == result["total_replacements"] == 0
    assert len(result["errors"]) == 1
    assert all(text in result["errors"][0] for text in (source.name, field, "Excel 1004"))
    writable.Save.assert_not_called()
    writable.SaveAs.assert_not_called()
    writable.Close.assert_called_once_with(False)
    assert list(tmp_path.iterdir()) == [source] and source.read_bytes() == b"original"


def test_legacy_upgrade_preserves_existing_destination_and_continues(tmp_path, legacy_upgrade):
    handler, _, save_as, (legacy_suffix, modern_suffix), open_document = legacy_upgrade
    source = tmp_path / f"report{legacy_suffix}"
    target = tmp_path / f"report{modern_suffix}"
    other = tmp_path / f"other{legacy_suffix}"
    source.write_bytes(b"old report")
    target.write_bytes(b"existing modern report")
    other.write_bytes(b"old other")

    def save(path, *, FileFormat):
        staged = Path(path)
        assert staged.parent == target.parent and staged.suffix == target.suffix
        staged.write_bytes(b"converted")

    save_as.side_effect = save
    result = handler.batch_replace(
        [source, other],
        UPGRADE_OPERATIONS,
        upgrade_format=True,
    )

    assert {Path(call.args[0]) for call in open_document.call_args_list} == {other}
    assert target.read_bytes() == b"existing modern report"
    assert source.read_bytes() == b"old report"
    assert result["success_count"] == result["total_replacements"] == 1
    assert len(result["errors"]) == 1 and target.name in result["errors"][0]
    assert result["upgraded"] == {other: other.with_suffix(modern_suffix)}
    assert other.with_suffix(modern_suffix).read_bytes() == b"converted"
    assert not other.exists()


def test_legacy_upgrade_leaves_destination_created_during_save(tmp_path, legacy_upgrade):
    handler, _, save_as, (legacy_suffix, modern_suffix), _ = legacy_upgrade
    source = tmp_path / f"report{legacy_suffix}"
    target = tmp_path / f"report{modern_suffix}"
    source.write_bytes(b"old report")

    def save(path, *, FileFormat):
        target.write_bytes(b"new file from another process")
        Path(path).write_bytes(b"converted")

    save_as.side_effect = save
    result = handler.batch_replace(
        [source],
        UPGRADE_OPERATIONS,
        upgrade_format=True,
    )

    assert target.read_bytes() == b"new file from another process"
    assert source.read_bytes() == b"old report"
    assert result["success_count"] == result["total_replacements"] == 0
    assert len(result["errors"]) == 1 and target.name in result["errors"][0]
    assert set(tmp_path.iterdir()) == {source, target}


@pytest.mark.parametrize("close_outcome", ["error", "cancel"])
def test_legacy_upgrade_preserves_source_when_close_fails_or_cancels(
    tmp_path, legacy_upgrade, close_outcome
):
    handler, document, save_as, (legacy_suffix, modern_suffix), _ = legacy_upgrade
    source = tmp_path / f"report{legacy_suffix}"
    target = tmp_path / f"report{modern_suffix}"
    source.write_bytes(b"old report")
    saved = False
    cancelled = False
    published_when_closing = []

    def save(path, *, FileFormat):
        nonlocal saved
        Path(path).write_bytes(b"converted")
        saved = True

    def close(*args):
        nonlocal cancelled
        if not saved:
            return
        published_when_closing.append(target.exists())
        if close_outcome == "error":
            raise RuntimeError("close denied")
        cancelled = True

    save_as.side_effect = save
    document.Close.side_effect = close
    result = handler.batch_replace(
        [source],
        UPGRADE_OPERATIONS,
        upgrade_format=True,
        cancel_check=lambda: cancelled,
    )

    assert published_when_closing and not any(published_when_closing)
    assert source.read_bytes() == b"old report"
    assert set(tmp_path.iterdir()) == {source}
    assert result["success_count"] == result["total_replacements"] == 0
    assert len(result["errors"]) == 1
    assert ("close denied" if close_outcome == "error" else "已请求取消") in result["errors"][0]


def test_legacy_upgrade_reports_retained_source_on_delete_failure(
    tmp_path, legacy_upgrade, monkeypatch
):
    handler, _, save_as, (legacy_suffix, modern_suffix), _ = legacy_upgrade
    source = tmp_path / f"report{legacy_suffix}"
    target = tmp_path / f"report{modern_suffix}"
    source.write_bytes(b"old report")
    unlink = Path.unlink

    def delete(path, missing_ok=False):
        # 源文件可能已被移到专属恢复目录，按实际要删除的旧格式原件注入故障。
        if path.suffix == legacy_suffix and path.is_file() and path.read_bytes() == b"old report":
            raise PermissionError("delete denied")
        unlink(path, missing_ok=missing_ok)

    def save(path, *, FileFormat):
        staged = Path(path)
        assert staged.parent == target.parent and staged.suffix == target.suffix
        staged.write_bytes(b"converted")

    monkeypatch.setattr(Path, "unlink", delete)
    save_as.side_effect = save
    result = handler.batch_replace(
        [source],
        UPGRADE_OPERATIONS,
        upgrade_format=True,
    )

    assert source.read_bytes() == b"old report"
    assert target.read_bytes() == b"converted"
    assert set(tmp_path.iterdir()) == {source, target}
    assert result["success_count"] == result["total_replacements"] == 0
    assert len(result["errors"]) == 1
    assert all(
        piece in result["errors"][0] for piece in (str(source), str(target), "delete denied")
    )


def test_legacy_upgrade_reports_save_and_close_errors(tmp_path, legacy_upgrade):
    handler, document, save_as, (legacy_suffix, modern_suffix), _ = legacy_upgrade
    source = tmp_path / f"report{legacy_suffix}"
    target = tmp_path / f"report{modern_suffix}"
    source.write_bytes(b"old report")
    save_started = False

    def save(path, *, FileFormat):
        nonlocal save_started
        Path(path).write_bytes(b"partial conversion")
        save_started = True
        raise RuntimeError("save denied")

    def close(*args):
        if save_started:
            raise RuntimeError("close denied")

    save_as.side_effect = save
    document.Close.side_effect = close
    result = handler.batch_replace([source], UPGRADE_OPERATIONS, upgrade_format=True)

    assert source.read_bytes() == b"old report"
    assert not target.exists()
    assert set(tmp_path.iterdir()) == {source}
    assert result["success_count"] == result["total_replacements"] == 0
    assert len(result["errors"]) == 1
    assert all(piece in result["errors"][0] for piece in ("save denied", "close denied"))


def test_legacy_upgrade_preserves_external_change_to_source_during_save(tmp_path, legacy_upgrade):
    handler, _, save_as, (legacy_suffix, _), _ = legacy_upgrade
    source = tmp_path / f"report{legacy_suffix}"
    source.write_bytes(b"old report")

    def save(path, *, FileFormat):
        Path(path).write_bytes(b"converted")
        source.write_bytes(b"newer report from another writer")

    save_as.side_effect = save
    result = handler.batch_replace([source], UPGRADE_OPERATIONS, upgrade_format=True)

    assert source.read_bytes() == b"newer report from another writer"
    assert set(tmp_path.iterdir()) == {source}
    assert result["success_count"] == result["total_replacements"] == 0
    assert len(result["errors"]) == 1
    assert str(source) in result["errors"][0] and "发生变化" in result["errors"][0]
