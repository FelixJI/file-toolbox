"""excel-merge CLI 测试:预览默认、--yes 执行、参数校验、失败退出码。

全部基于程序化生成的虚构 xlsx,不触发 COM。
"""

from openpyxl import load_workbook
from typer.testing import CliRunner

from file_toolbox.cli.main import app

runner = CliRunner()


def test_preview_lists_plan_without_writing(make_xlsx, tmp_path):
    """默认预览:列出 工作表 -> 合并后名称,不产生输出文件。"""
    a = make_xlsx("a.xlsx", {"Sheet1": [["v"]], "数据": [["x"]]})
    b = make_xlsx("b.xlsx", {"Sheet1": [["v"]]})

    r = runner.invoke(app, ["excel-merge", str(a), str(b)])

    assert r.exit_code == 0
    assert "a.xlsx | Sheet1 -> a-Sheet1" in r.output
    assert "b.xlsx | Sheet1 -> b-Sheet1" in r.output
    assert "预览模式" in r.output
    assert not (tmp_path / "合并结果.xlsx").exists()


def test_preview_marks_hidden_and_failed(make_xlsx, tmp_path):
    """预览中标出隐藏工作表跳过与读取失败文件。"""
    a = make_xlsx("a.xlsx", {"S": [["v"]]}, extra_sheets={"H": "hidden"})
    bad = tmp_path / "bad.xlsx"
    bad.write_bytes(b"nope")

    r = runner.invoke(app, ["excel-merge", str(a), str(bad)])

    assert r.exit_code == 0
    assert "a.xlsx | H [跳过:隐藏工作表]" in r.output
    assert "bad.xlsx [失败]" in r.output


def test_execute_writes_default_output(make_xlsx, tmp_path):
    """--yes 执行:默认输出到首个源文件目录,工作表按文件顺序合并。"""
    a = make_xlsx("a.xlsx", {"S1": [["a"]]})
    b = make_xlsx("b.xlsx", {"S2": [["b"]]})

    r = runner.invoke(app, ["excel-merge", str(a), str(b), "--yes"])

    assert r.exit_code == 0
    out = tmp_path / "合并结果.xlsx"
    assert out.is_file()
    assert load_workbook(out).sheetnames == ["a-S1", "b-S2"]
    assert "完成: 2 个工作表" in r.output


def test_execute_custom_output_and_options(make_xlsx, tmp_path):
    """-o 自定义输出;--naming keep / --mode formulas / --include-hidden 生效。"""
    a = make_xlsx("a.xlsx", {"S": [["=SUM(1,2)"]]}, extra_sheets={"H": "hidden"})
    out = tmp_path / "sub" / "out.pq"  # 非法后缀也应归一为 .xlsx

    r = runner.invoke(
        app,
        [
            "excel-merge",
            str(a),
            "--yes",
            "-o",
            str(out),
            "--naming",
            "keep",
            "--mode",
            "formulas",
            "--include-hidden",
        ],
    )

    assert r.exit_code == 0
    real_out = tmp_path / "sub" / "out.xlsx"
    wb = load_workbook(real_out)
    assert wb.sheetnames == ["S", "H"]
    assert wb["S"]["A1"].value == "=SUM(1,2)"


def test_dir_batch_and_unsupported_warning(make_xlsx, tmp_path):
    """--dir 批量加入:txt 被忽略并提示,仅 xlsx 参与合并。"""
    make_xlsx("a.xlsx", {"S": [["v"]]})
    (tmp_path / "note.txt").write_text("x")

    r = runner.invoke(app, ["excel-merge", "--dir", str(tmp_path), "--yes"])

    assert r.exit_code == 0
    assert "已忽略 1 个不支持的文件" in r.output
    assert (tmp_path / "合并结果.xlsx").is_file()


def test_no_supported_files_errors(tmp_path):
    """只有不支持的文件 → 报错退出 1。"""
    f = tmp_path / "a.txt"
    f.write_text("x")
    r = runner.invoke(app, ["excel-merge", str(f)])
    assert r.exit_code == 1
    assert "未选择任何受支持的 Excel 文件" in r.output


def test_invalid_naming_rejected(make_xlsx):
    a = make_xlsx("a.xlsx", {"S": [["v"]]})
    r = runner.invoke(app, ["excel-merge", str(a), "--naming", "bad", "--yes"])
    assert r.exit_code == 1
    assert "无效的 --naming" in r.output


def test_invalid_mode_rejected(make_xlsx):
    a = make_xlsx("a.xlsx", {"S": [["v"]]})
    r = runner.invoke(app, ["excel-merge", str(a), "--mode", "bad", "--yes"])
    assert r.exit_code == 1
    assert "无效的 --mode" in r.output


def test_dir_not_a_directory_errors(make_xlsx, tmp_path):
    """--dir 指向文件 → 友好报错而非 traceback。"""
    f = tmp_path / "f.xlsx"
    f.write_bytes(b"")
    r = runner.invoke(app, ["excel-merge", "--dir", str(f)])
    assert r.exit_code == 1
    assert "不是目录" in r.output


def test_execute_all_failed_exits_nonzero(tmp_path):
    """全部源文件失败 → 退出码 1 并给出原因。"""
    bad = tmp_path / "bad.xlsx"
    bad.write_bytes(b"nope")
    r = runner.invoke(app, ["excel-merge", str(bad), "--yes"])
    assert r.exit_code == 1
    assert "全部源文件读取失败" in r.output


def test_output_auto_numbered_when_exists(make_xlsx, tmp_path):
    """输出已存在时自动加序号,原文件不被覆盖。"""
    a = make_xlsx("a.xlsx", {"S": [["v"]]})
    out = tmp_path / "合并结果.xlsx"
    out.write_text("precious")

    r = runner.invoke(app, ["excel-merge", str(a), "--yes", "-o", str(out)])

    assert r.exit_code == 0
    assert out.read_text(encoding="utf-8") == "precious"
    assert (tmp_path / "合并结果_1.xlsx").is_file()


def test_output_close_failure_reports_saved_output(make_xlsx, tmp_path, monkeypatch):
    from file_toolbox.core.excel_merge import ExcelMergeService

    source = make_xlsx("source.xlsx", {"Data": [["kept"]]})
    dest = ExcelMergeService()._new_workbook()

    def close():
        raise OSError("destination close fault")

    monkeypatch.setattr(dest, "close", close)
    monkeypatch.setattr(ExcelMergeService, "_new_workbook", lambda self: dest)
    output = tmp_path / "out.xlsx"
    result = runner.invoke(app, ["excel-merge", str(source), "-o", str(output), "--yes"])
    assert result.exit_code == 1
    assert "destination close fault" in result.output
    assert "完成: 1 个工作表" in result.output
    wb = load_workbook(output)
    try:
        assert wb["source-Data"]["A1"].value == "kept"
    finally:
        wb.close()


def test_formulas_preview_explains_redirect_and_yes_executes(make_xlsx, tmp_path):
    """公式模式:预览说明重定向并标注每个表改写数量,--yes 后公式指向各自的明细表。"""
    sheets = {"汇总": [["=明细!$B$2"]], "明细": [[120]]}
    east = make_xlsx("东区.xlsx", sheets)
    west = make_xlsx("西区.xlsx", {**sheets, "明细": [[980]]})
    out = tmp_path / "汇总.xlsx"
    args = [
        "excel-merge",
        str(east),
        str(west),
        "--mode",
        "formulas",
        "--naming",
        "keep",
        "-o",
        str(out),
    ]

    preview = runner.invoke(app, args)

    assert preview.exit_code == 0
    assert "公式模式会保留公式，把同一文件内的直接跨表引用改到合并后的工作表名" in preview.output
    assert "东区.xlsx | 汇总 -> 汇总\n" in preview.output  # 表名未变、无需改写:不加备注
    assert "西区.xlsx | 汇总 -> 汇总~2 [重定向 1 处跨表公式]" in preview.output
    assert "西区.xlsx | 明细 -> 明细~2\n" in preview.output  # 无跨表公式的表不加备注
    assert not out.exists()

    done = runner.invoke(app, [*args, "--yes"])

    assert done.exit_code == 0
    wb = load_workbook(out)
    try:
        assert (wb["汇总"]["A1"].value, wb["汇总~2"]["A1"].value) == (
            "=明细!$B$2",
            "='明细~2'!$B$2",
        )
    finally:
        wb.close()


def test_formulas_unsafe_reference_is_located_and_rest_merged(make_xlsx, tmp_path):
    """引用未包含的隐藏表:预览与执行都给出位置与纠正方式,其余文件照常合并,退出码 1。"""
    bad = make_xlsx("bad.xlsx", {"汇总": [["=隐藏!A1"]]}, extra_sheets={"隐藏": "hidden"})
    good = make_xlsx("good.xlsx", {"汇总": [["=明细!A1"]], "明细": [[1]]})
    out = tmp_path / "out.xlsx"
    args = ["excel-merge", str(bad), str(good), "--mode", "formulas", "-o", str(out)]

    preview = runner.invoke(app, args)

    assert preview.exit_code == 0
    assert (
        "bad.xlsx [失败] 无法重定向公式: 汇总!A1 (=隐藏!A1): 引用了未进入输出的隐藏工作表「隐藏」"
        in (preview.output)
    )
    assert "--include-hidden" in preview.output
    assert "good.xlsx | 汇总 -> good-汇总 [重定向 1 处跨表公式]" in preview.output
    assert not out.exists()

    done = runner.invoke(app, [*args, "--yes"])

    assert done.exit_code == 1
    assert "失败: bad.xlsx - 无法重定向公式: 汇总!A1" in done.output
    assert "完成: 2 个工作表" in done.output
    wb = load_workbook(out)
    try:
        assert wb.sheetnames == ["good-汇总", "good-明细"]
        assert wb["good-汇总"]["A1"].value == "='good-明细'!A1"
    finally:
        wb.close()
