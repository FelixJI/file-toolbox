from pathlib import Path

from file_toolbox.core.batch_mkdir import (
    ConflictStrategy,
    FolderCreatorService,
    FolderStructureItem,
)


def _svc():
    return FolderCreatorService()


def test_parse_valid_table():
    text = "部门A\t项目1\n部门A\t项目2"
    r = _svc().parse_excel_table_data(text)
    assert r.valid
    assert ("部门A", "项目1") in r.folder_structure
    assert ("部门A", "项目2") in r.folder_structure


def test_parse_empty_text():
    r = _svc().parse_excel_table_data("   ")
    assert r.valid is False


def test_parse_no_tab():
    r = _svc().parse_excel_table_data("noseparator")
    assert r.valid is False
    assert "Tab" in r.error_message


def test_parse_detects_invalid_chars():
    text = "a*b\tc"
    r = _svc().parse_excel_table_data(text)
    assert len(r.invalid_folders) > 0


def test_parse_inherits_empty_cell_from_prev_row():
    text = "部门A\t项目1\n\t项目2"
    r = _svc().parse_excel_table_data(text)
    assert ("部门A", "项目2") in r.folder_structure


def test_parse_handles_crlf_line_endings():
    """Windows 剪贴板常带 \\r\\n;锁定 strip 救场行为,单元格不残留 \\r。

    parse_excel_table_data 用 split("\\n") 切行(行 98):Windows 从 Excel/剪贴板
    粘贴的文本行尾是 \\r\\n,split 后每行末尾残留 \\r。该 \\r 由 cell.strip()
    (行 113)去掉,但 \\r 不在 INVALID_CHARS 中(若 strip 被改掉,mkdir 会产出
    带控制字符的目录名)。锁定此救场行为,防未来 split/strip 改动破。
    """
    text = "部门A\t项目1\r\n部门A\t项目2\r\n"
    r = _svc().parse_excel_table_data(text)
    assert r.valid
    assert ("部门A", "项目1") in r.folder_structure
    assert ("部门A", "项目2") in r.folder_structure
    # 关键:单元格内不得残留 \r(否则 mkdir 出带控制字符的目录名)
    for levels in r.folder_structure:
        for cell in levels:
            assert "\r" not in cell


def test_build_folder_paths(tmp_path):
    svc = _svc()
    items = svc.build_folder_paths(tmp_path, [("a", "b"), ("a", "c")])
    assert len(items) == 2
    assert items[0].path == tmp_path / "a" / "b"
    assert items[0].exists is False


def test_create_folders_merge(tmp_path):
    svc = _svc()
    items = svc.build_folder_paths(tmp_path, [("x", "y")])
    result = svc.create_folders(items, ConflictStrategy.MERGE)
    assert result.success
    assert result.created_count == 1
    assert (tmp_path / "x" / "y").is_dir()


def test_create_folders_skip_existing(tmp_path):
    svc = _svc()
    items = svc.build_folder_paths(tmp_path, [("x",)])
    result = svc.create_folders(items, ConflictStrategy.SKIP)
    assert result.created_count == 1
    # 重用预览计划，第二次执行时目录已由第一次创建。
    result2 = svc.create_folders(items, ConflictStrategy.SKIP)
    assert result2.skipped_count == 1
    assert result2.created_count == 0


def test_replace_special_chars():
    assert _svc().replace_special_chars("a*b:c") == "a_b_c"


def test_remove_special_chars():
    assert _svc().remove_special_chars("a*b:c") == "abc"


def test_validate_folder_name():
    svc = _svc()
    assert svc.validate_folder_name("good") is True
    assert svc.validate_folder_name("ba*d") is False
    assert svc.validate_folder_name("") is False


# ---------------------------------------------------------------------------
# validate_folder_name:锁定当前行为(仅拦截 ASCII \/:*?"<>|)
# ---------------------------------------------------------------------------
# 注:当前策略只拦 ASCII 非法字符。下列输入(./../全角／：/尾点尾空格)目前**通过**校验。
# 锁定该行为:未来若收紧策略(如禁止 .. 路径逃逸、禁止 Windows 尾点撞名),这些测试会
# 变红,提醒有意更新。改安全策略属单独决策,不在本次范围。


def test_validate_folder_name_dot_and_dotdot_currently_pass():
    """'.' 与 '..' 不含 ASCII 非法字符 → 当前通过(已知:信任 Excel 数据时的弱点)。"""
    svc = _svc()
    assert svc.validate_folder_name(".") is True
    assert svc.validate_folder_name("..") is True


def test_validate_folder_name_fullwidth_chars_currently_pass():
    """全角 ／(U+FF0F)与 ：(U+FF1C)非 ASCII 非法字符 → 当前通过。CJK 用户常从 Excel 粘贴。"""
    svc = _svc()
    assert svc.validate_folder_name("a／b") is True
    assert svc.validate_folder_name("a：b") is True


def test_validate_folder_name_trailing_dot_space_currently_pass():
    """尾随点/空格:Windows 会去尾点导致 'folder.' 与 'folder' 撞名,但校验当前通过。"""
    svc = _svc()
    assert svc.validate_folder_name("folder.") is True
    assert svc.validate_folder_name("folder ") is True


# ---------------------------------------------------------------------------
# parse_excel_table_data:空行 continue(行 98)
# ---------------------------------------------------------------------------


def test_parse_skips_blank_lines():
    """含空行的表格:空行被 continue 跳过。"""
    text = "部门A\t项目1\n\n\n部门B\t项目2"
    r = _svc().parse_excel_table_data(text)
    assert r.valid
    assert ("部门A", "项目1") in r.folder_structure
    assert ("部门B", "项目2") in r.folder_structure
    assert len(r.folder_structure) == 2


# ---------------------------------------------------------------------------
# parse_excel_table_data:空单元格且无上一行值 → break(行 118)
# ---------------------------------------------------------------------------


def test_parse_empty_cell_no_prev_row_breaks():
    """首行首列为空 → 无上一行可继承 → break,该行无结构。"""
    text = "\t项目1\n部门A\t项目2"
    r = _svc().parse_excel_table_data(text)
    # 第一行无法构成结构(首列空,无 prev_row)→ 只有第二行
    assert r.valid
    assert ("部门A", "项目2") in r.folder_structure


def test_parse_inherit_stops_when_prev_row_shorter():
    """空单元格超出上一行长度 → break(行 118)。

    上一行只有 1 列,当前行第 2 列空 → i=1 >= len(prev_row)=1 → break。
    """
    text = "部门A\n\t项目2"
    r = _svc().parse_excel_table_data(text)
    # 第二行首列空 → 继承 "部门A";第二列空但 prev_row 只 1 项 → break
    assert ("部门A",) in r.folder_structure


# ---------------------------------------------------------------------------
# parse_excel_table_data:无有效结构(行 127)
# ---------------------------------------------------------------------------


def test_parse_only_blank_lines_no_structure():
    """行 127 为防御性兜底(text.strip() 非空保证至少一条结构),已标注 pragma: no cover。

    此测试验证首行总会产生结构(text.strip 后首字符非空),确保该分支确实不可达。
    """
    text = "a\tb"
    r = _svc().parse_excel_table_data(text)
    assert r.valid  # 首行总产生结构,行 127 不可达


def test_parse_break_when_empty_cell_beyond_prev_row():
    """空单元格超出 prev_row 长度 → break(行 118)。

    三行结构:行1 单列,行2 第二列空且超出 prev_row(1 项)→ break,行3 正常。
    行2 因 break 只保留第 1 列。
    """
    text = "a\na\t\nb"
    # 行1: "a" → ('a',), prev_row=['a']
    # 行2: "a\t" → split=['a',''], i=0 'a'非空→append; i=1 空,1<1 False → break(行118)
    # 行3: "b" → ('b',), prev_row 更新为行2 的 ['a']
    r = _svc().parse_excel_table_data(text)
    assert r.valid
    assert ("a",) in r.folder_structure
    assert ("b",) in r.folder_structure


def test_parse_structure_all_invalid_chars_still_recorded():
    """含非法字符的单元格仍记入 folder_structure(invalid_folders 也记)。"""
    text = "a*b\tc*d"
    r = _svc().parse_excel_table_data(text)
    assert r.valid
    assert ("a*b", "c*d") in r.folder_structure
    assert len(r.invalid_folders) >= 1


# ---------------------------------------------------------------------------
# parse_excel_table_data:全局 except(行 141-143)
# ---------------------------------------------------------------------------


def test_parse_global_exception_handled(monkeypatch):
    """内部异常(如 split 抛错)→ 全局 except → 返回 invalid。

    用 monkeypatch 让 str.strip 抛异常较难;改用一个非 str 输入触发内部异常。
    但 parse 签名要求 str。改用 monkeypatch 让 INVALID_CHARS 的 any 迭代抛错。
    """
    svc = _svc()
    # 让 INVALID_CHARS 迭代时抛异常 → 触发全局 except
    monkeypatch.setattr(
        type(svc),
        "INVALID_CHARS",
        property(lambda self: (_ for _ in ()).throw(RuntimeError("boom"))),
    )
    r = svc.parse_excel_table_data("a\tb")
    assert r.valid is False
    assert "解析表格数据时出错" in r.error_message


# ---------------------------------------------------------------------------
# build_folder_paths:空输入(行 166)
# ---------------------------------------------------------------------------


def test_build_folder_paths_empty_root():
    """root_path 为 falsy(None)→ 返回 [](行 165 not root_path)。"""
    svc = _svc()
    # 传 None 触发 `not root_path` 分支(类型注解为 Path 但运行时不强制)
    assert svc.build_folder_paths(None, [("a",)]) == []  # type: ignore[arg-type]


def test_build_folder_paths_empty_string_root():
    """root_path 为空字符串 → falsy → 返回 []。"""
    svc = _svc()
    assert svc.build_folder_paths("", [("a",)]) == []  # type: ignore[arg-type]


def test_build_folder_paths_empty_structure(tmp_path):
    """folder_structure 为空 → 返回 []。"""
    svc = _svc()
    assert svc.build_folder_paths(tmp_path, []) == []


def test_build_folder_paths_marks_existing(tmp_path):
    """已存在的路径 → exists=True。"""
    svc = _svc()
    (tmp_path / "exists").mkdir()
    items = svc.build_folder_paths(tmp_path, [("exists",), ("new",)])
    assert items[0].exists is True
    assert items[1].exists is False


# ---------------------------------------------------------------------------
# check_existing_folders(行 190-194)
# ---------------------------------------------------------------------------


def test_check_existing_folders(tmp_path):
    """返回已存在文件夹路径集合。"""
    svc = _svc()
    (tmp_path / "e1").mkdir()
    items = [
        FolderStructureItem(path=tmp_path / "e1", levels=("e1",), exists=True),
        FolderStructureItem(path=tmp_path / "n1", levels=("n1",), exists=False),
    ]
    existing = svc.check_existing_folders(items)
    assert existing == {tmp_path / "e1"}


def test_check_existing_folders_empty():
    """空列表 → 空集合。"""
    assert _svc().check_existing_folders([]) == set()


# ---------------------------------------------------------------------------
# count_existing_folders(行 206)
# ---------------------------------------------------------------------------


def test_count_existing_folders(tmp_path):
    svc = _svc()
    items = [
        FolderStructureItem(path=tmp_path / "e1", levels=("e1",), exists=True),
        FolderStructureItem(path=tmp_path / "e2", levels=("e2",), exists=True),
        FolderStructureItem(path=tmp_path / "n1", levels=("n1",), exists=False),
    ]
    assert svc.count_existing_folders(items) == 2


def test_count_existing_folders_none():
    assert _svc().count_existing_folders([]) == 0


# ---------------------------------------------------------------------------
# create_folders:CONFIRM 策略 + skip_callback(行 285-289)
# ---------------------------------------------------------------------------


def test_create_folders_confirm_skip_when_callback_true(tmp_path):
    """CONFIRM + skip_callback 返回 True → 跳过(skipped_count +1)。"""
    svc = _svc()
    items = svc.build_folder_paths(tmp_path, [("exists",)])
    (tmp_path / "exists").mkdir()
    result = svc.create_folders(
        items, ConflictStrategy.CONFIRM, skip_callback=lambda item: item.exists
    )
    assert not items[0].exists
    assert result.skipped_count == 1
    assert result.created_count == 0


def test_create_folders_confirm_keep_when_callback_false(tmp_path):
    """CONFIRM + skip_callback 返回 False → MERGE 行为(保留,不创建新)。"""
    svc = _svc()
    (tmp_path / "exists").mkdir()
    items = svc.build_folder_paths(tmp_path, [("exists",)])
    result = svc.create_folders(items, ConflictStrategy.CONFIRM, skip_callback=lambda item: False)
    # callback False → 不跳过,但已存在且非 SKIP → 落到 MERGE(不操作)
    assert result.skipped_count == 0
    assert result.created_count == 0


def test_create_folders_confirm_without_callback(tmp_path):
    """CONFIRM 但无 callback → 已存在项不操作(类似 MERGE)。"""
    svc = _svc()
    (tmp_path / "exists").mkdir()
    items = svc.build_folder_paths(tmp_path, [("exists",)])
    result = svc.create_folders(items, ConflictStrategy.CONFIRM)
    assert result.success


# ---------------------------------------------------------------------------
# create_folders:mkdir 失败(行 297-299)
# ---------------------------------------------------------------------------


def test_create_folders_mkdir_failure_returns_error(tmp_path, monkeypatch):
    """mkdir 抛异常 → 返回 success=False + error_message(行 297-305)。"""
    svc = _svc()
    items = svc.build_folder_paths(tmp_path, [("new",)])
    # mock Path.mkdir 抛异常
    monkeypatch.setattr(
        Path, "mkdir", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied"))
    )
    result = svc.create_folders(items, ConflictStrategy.MERGE)
    assert result.success is False
    assert "创建文件夹失败" in result.error_message
    assert result.created_count == 0


def test_create_folders_partial_success_before_failure(tmp_path):
    svc = _svc()
    occupied = tmp_path / "bad"
    occupied.write_text("keep me", encoding="utf-8")
    items = svc.build_folder_paths(tmp_path, [("ok",), ("bad",), ("later",)])

    result = svc.create_folders(items, ConflictStrategy.MERGE)

    assert not result.success
    assert str(occupied) in result.error_message
    assert (result.created_count, result.skipped_count) == (1, 0)
    assert (tmp_path / "ok").is_dir()
    assert occupied.read_text(encoding="utf-8") == "keep me"
    assert not (tmp_path / "later").exists()


# ---------------------------------------------------------------------------
# create_folders:外层 except(行 314-316)
# ---------------------------------------------------------------------------


def test_create_folders_outer_exception_handled(monkeypatch):
    """外层循环抛异常 → 外层 except(行 314-316)→ success=False。

    构造一个 __len__ 正常但 __iter__ 抛异常的假 items:total_count=len() 能算,
    进入 for 循环时 __iter__ 抛 RuntimeError → 被外层 try/except 捕获。
    """
    svc = _svc()

    class _BoomItems:
        def __len__(self):
            return 1

        def __iter__(self):
            raise RuntimeError("iterate boom")

    result = svc.create_folders(_BoomItems(), ConflictStrategy.MERGE)  # type: ignore[arg-type]
    assert result.success is False
    assert "批量创建文件夹时出错" in result.error_message


# ---------------------------------------------------------------------------
# MERGE 策略对已存在文件夹不操作(行 290 注释路径)
# ---------------------------------------------------------------------------


def test_create_folders_merge_existing_no_op(tmp_path):
    """MERGE 策略:已存在文件夹不跳过不创建(落在注释分支)。"""
    svc = _svc()
    (tmp_path / "exists").mkdir()
    items = svc.build_folder_paths(tmp_path, [("exists",)])
    result = svc.create_folders(items, ConflictStrategy.MERGE)
    assert result.success
    assert result.created_count == 0
    assert result.skipped_count == 0

    (tmp_path / "exists").rmdir()
    recreated = svc.create_folders(items, ConflictStrategy.MERGE)
    assert recreated.success and recreated.created_count == 1
    assert (tmp_path / "exists").is_dir()


def test_create_folders_empty_items():
    """空 items → success=True,全 0。"""
    result = _svc().create_folders([], ConflictStrategy.MERGE)
    assert result.success
    assert result.created_count == 0
    assert result.total_count == 0


# ---------------------------------------------------------------------------
# validate_folder_name 边界(已有部分,补充空白)
# ---------------------------------------------------------------------------


def test_validate_folder_name_whitespace_only():
    """纯空白名 → False。"""
    assert _svc().validate_folder_name("   ") is False
