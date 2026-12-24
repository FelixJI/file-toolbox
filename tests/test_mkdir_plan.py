"""按月份准备目录，核对预览、有效目录和实际未处理范围。"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from file_toolbox.cli.main import app
from file_toolbox.core.batch_mkdir import (
    ConflictStrategy,
    FolderCreatorService,
    FolderStructureItem,
)


def invoke(*args):
    return CliRunner().invoke(app, ["mkdir", *args])


@pytest.fixture(autouse=True)
def temporary_workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


@pytest.mark.parametrize("name", ["..", ".", "", "项目.", "项目 ", "甲/乙", "a\\b", "\x00"])
def test_unsafe_level_does_not_create_even_an_earlier_directory(tmp_path, name):
    root = tmp_path / "十一月"
    service = FolderCreatorService()
    plan = service.build_folder_paths(root, [("先到",), (name, "报销单")])
    result = service.create_folders(plan)
    assert not result.success and result.created_count == 0
    assert not root.exists() and not (tmp_path / "报销单").exists()
    assert "2" in result.error_message


def test_level_list_preserves_the_root_and_empty_components(tmp_path):
    args = ["--root", "十一月", "--levels", "../上月", "--levels", "合同//票据"]
    for suffix in ([], ["--yes"]):
        result = invoke(*args, *suffix)
        assert result.exit_code != 0
        assert ".." in result.output and "空" in result.output
        assert not (tmp_path / "十一月").exists() and not (tmp_path / "上月").exists()
        assert not (tmp_path / ".file_toolbox").exists()


def test_normalized_parent_collision_prevents_mixed_departments_and_can_be_corrected(tmp_path):
    table = tmp_path / "部门.tsv"
    table.write_text("甲?部\t一月\n\n甲*部\t二月\n", encoding="utf-8-sig")
    args = ["--root", "十二月", "--from-table", str(table)]
    for suffix in ([], ["--yes"]):
        result = invoke(*args, *suffix)
        assert result.exit_code != 0
        assert all(word in result.output for word in ("甲?部", "甲*部", "甲_部", "冲突", "第 3 行"))
        assert not Path("十二月").exists()
    table.write_text("甲?部\t一月\n\t二月\n乙部\t销售／发票\n", encoding="utf-8-sig")
    assert invoke(*args, "--yes").exit_code == 0
    assert {str(path.relative_to("十二月").as_posix()) for path in Path("十二月").rglob("*")} == {
        "甲_部",
        "甲_部/一月",
        "甲_部/二月",
        "乙部",
        "乙部/销售／发票",
    }


def test_mixed_month_shows_file_blocker_and_unattempted_rows_then_resumes(tmp_path):
    root = tmp_path / "十月"
    occupied = root / "票据"
    old = root / "原有"
    old.mkdir(parents=True)
    occupied.write_text("不可变", encoding="utf-8")
    args = ["--root", str(root)]
    for value in ("原有", "清单/一月", "票据/二月", "合同/原件", "清单/一月"):
        args.extend(("--levels", value))
    preview = invoke(*args)
    assert all(word in preview.output for word in ("已存在", "新建", "文件占位", "重复", "第 2 行"))
    assert "第 4 行 [暂不创建]" in preview.output
    assert set(root.iterdir()) == {old, occupied}
    assert not (tmp_path / ".file_toolbox").exists()
    initial = invoke(*args, "--yes")
    assert initial.exit_code != 0
    assert "第 3 行" in initial.output and "未处理 2" in initial.output
    assert "新建 1" in initial.output and "文件占位" in initial.output
    assert (root / "清单/一月").is_dir() and not (root / "合同").exists()
    corrected = ["票据副本/二月" if a == "票据/二月" else a for a in args]
    done = invoke(*corrected, "--yes")
    assert done.exit_code == 0 and "新建 2" in done.output
    assert (root / "票据副本/二月").is_dir() and (root / "合同/原件").is_dir()
    again = invoke(*corrected, "--on-conflict", "skip", "--yes")
    assert again.exit_code == 0 and "新建 0" in again.output and "重复" in again.output
    assert occupied.read_text(encoding="utf-8") == "不可变" and old.is_dir()


def test_duplicate_directory_prompts_only_once_for_explicit_confirmation(tmp_path):
    svc = FolderCreatorService()
    (tmp_path / "共享").mkdir()
    planned = svc.build_folder_paths(tmp_path, [("共享",), ("共享",)])
    seen = []
    result = svc.create_folders(
        planned, ConflictStrategy.CONFIRM, skip_callback=lambda it: seen.append(it.path) is None
    )
    assert result.success and seen == [tmp_path / "共享"]
    assert result.created_count == 0 and result.skipped_count == 1


def _link_directory(link, other):
    if os.name == "nt":
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(other)],
            check=True,
            capture_output=True,
        )
        assert link.is_junction()
    else:
        link.symlink_to(other, target_is_directory=True)


def test_outside_link_detected_initially_and_if_created_between_preview_and_confirm(tmp_path):
    root = tmp_path / "二月"
    other = tmp_path / "一月"
    root.mkdir()
    other.mkdir()
    svc = FolderCreatorService()
    items = svc.build_folder_paths(root, [("转交", "复核")])
    link = root / "转交"
    _link_directory(link, other)
    assert not svc.create_folders(items).success
    res = invoke("--root", str(root), "--levels", "转交/复核")
    assert res.exit_code != 0 and "根目录" in res.output
    assert not (other / "复核").exists()


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("\t报销\n财务\t凭据\n", "第 1 级为空"),
        ("客户\t\t回单\n财务\t凭据\n", "第 2 级为空"),
        ("业务部 \t合同\n业务部\t票据\n", "名称冲突"),
    ],
)
def test_table_never_loses_a_level_or_combines_different_original_names(content, reason):
    source = Path("结构.tsv")
    source.write_text(content, encoding="utf-8-sig")
    for suffix in ([], ["--yes"]):
        result = invoke("--root", "本月", "--from-table", str(source), *suffix)
        assert result.exit_code != 0
        assert reason in result.output and "第 1 行" in result.output
        assert not Path("本月").exists() and not Path(".file_toolbox").exists()


def test_inherited_cell_keeps_the_same_original_parent_after_trimming():
    source = Path("结构.tsv")
    source.write_text(" 业务部 \t 合同 \n\t票据\n", encoding="utf-8-sig")
    result = invoke("--root", "本月", "--from-table", str(source), "--yes")
    assert result.exit_code == 0
    assert set(Path("本月").rglob("*")) == {
        Path("本月/业务部"),
        Path("本月/业务部/合同"),
        Path("本月/业务部/票据"),
    }


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--from-table", "缺失.tsv"], "缺失.tsv"),
        (["--from-table", "编码错误.tsv"], "UTF-8"),
        (["--levels", "客服/工单", "--from-table", "清单.tsv"], "不能同时"),
    ],
)
def test_input_errors_explain_the_correction_without_partial_creation(arguments, message):
    Path("编码错误.tsv").write_bytes(b"\xff\t\xfe")
    Path("清单.tsv").write_text("财务\t发票\n", encoding="utf-8")
    result = invoke("--root", "本月", *arguments, "--yes")
    assert result.exit_code != 0 and message in result.output
    assert not Path("本月").exists() and not Path(".file_toolbox").exists()


def test_parent_created_by_earlier_row_even_when_later_row_is_not_reached(tmp_path):
    (tmp_path / "票据").write_text("原件", encoding="utf-8")
    args = ["--root", ".", "--levels", "财务/发票", "--levels", "票据", "--levels", "财务"]
    preview = invoke(*args)
    assert preview.exit_code == 1 and not Path("财务").exists()
    assert "第 3 行 [随第 1 行创建]" in preview.output

    result = invoke(*args, "--yes")
    assert result.exit_code == 1 and "未处理 1 行" in result.output
    assert Path("财务/发票").is_dir() and (tmp_path / "票据").is_file()


def test_only_first_blocker_stops_execution_and_repeated_targets_keep_their_origin(tmp_path):
    for name in ("票据", "表单"):
        (tmp_path / name).write_text("原件", encoding="utf-8")
    names = ("票据/一月", "票据/一月", "财务/发票", "财务", "表单")
    args = [arg for name in names for arg in ("--levels", name)]
    result = invoke("--root", ".", *args, "--yes")
    assert result.exit_code == 1 and not Path("财务").exists()
    assert "第 2 行 [重复，见第 1 行]" in result.output
    assert "第 4 行 [暂不创建]" in result.output
    assert "第 5 行 [文件占位]" in result.output
    assert result.output.count("执行将在此停止") == 1 and "未处理 4 行" in result.output


def test_missing_component_before_parent_reference_never_created(tmp_path, monkeypatch):
    # 模拟 POSIX 遇到不存在的中间组件；Windows 通常在系统调用前已折叠 ".."。
    root = tmp_path / "临时" / ".." / "十月"
    svc = FolderCreatorService()
    plan = svc.build_folder_paths(root, [("财务",)])
    create = os.mkdir

    def require_parents(path, *args, **kwargs):
        if ".." in Path(path).parts and not (tmp_path / "临时").exists():
            raise FileNotFoundError("临时")
        return create(path, *args, **kwargs)

    monkeypatch.setattr(os, "mkdir", require_parents)
    result = svc.create_folders(plan, root=str(root))
    assert result.success and (tmp_path / "十月/财务").is_dir()
    assert not (tmp_path / "临时").exists()


@pytest.mark.parametrize(("left", "right"), [("A?部", "a*部"), ("É?部", "e\u0301*部")])
def test_macos_rejects_colliding_parent_spellings_before_creating_children(
    tmp_path, monkeypatch, left, right
):
    monkeypatch.setattr(sys, "platform", "darwin")
    root = tmp_path / "收件"
    svc = FolderCreatorService()
    plan = svc.build_folder_paths(
        root, [(left, "发票"), (right, "合同")], transform=svc.replace_special_chars
    )
    assert "名称冲突" in plan[1].issue and "第 1 行" in plan[1].issue
    assert not svc.create_folders(plan, root=str(root)).success
    assert not root.exists()


def test_root_parent_resolution_is_shared_by_preview_and_conflict_reporting(tmp_path, monkeypatch):
    effective = tmp_path / "十月"
    (effective / "财务").mkdir(parents=True)
    (effective / "票据").write_text("原件", encoding="utf-8")
    root = tmp_path / "临时" / ".." / "十月"
    stat = Path.stat

    def require_parents(path, *args, **kwargs):
        if ".." in path.parts and not (tmp_path / "临时").exists():
            raise FileNotFoundError("临时")
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", require_parents)
    svc = FolderCreatorService()
    items = svc.build_folder_paths(root, [("财务",), ("票据",), ("合同",)])
    assert [item.status for item in items] == ["已存在", "文件占位", "暂不创建"]
    result = svc.create_folders(items, root=str(root))
    assert "文件占位" in result.error_message and "第 2 行" in result.error_message
    assert not (effective / "合同").exists() and not (tmp_path / "临时").exists()


def test_failed_blocker_check_preserves_creation_error_and_progress(tmp_path, monkeypatch):
    svc = FolderCreatorService()
    target = tmp_path / "财务" / ("合" * 86)
    plan = svc.build_folder_paths(tmp_path, [("财务", "合同"), ("财务", target.name), ("后续",)])
    make = Path.mkdir
    check = Path.is_dir

    def make_directory(path, *args, **kwargs):
        if path == target:
            raise OSError("文件名过长")
        return make(path, *args, **kwargs)

    def is_dir(path):
        if path == target:
            raise OSError("无法检查名称")
        return check(path)

    monkeypatch.setattr(Path, "mkdir", make_directory)
    monkeypatch.setattr(Path, "is_dir", is_dir)
    result = svc.create_folders(plan)
    assert not result.success and result.created_count == 1
    assert all(text in result.error_message for text in ("第 2 行", "文件名过长", "未处理 1 行"))
    assert (tmp_path / "财务/合同").is_dir() and not (tmp_path / "后续").exists()


def test_lookalike_roots_stay_distinct_for_preview_confirm_and_direct_calls(tmp_path):
    # 在 Windows 上这两个不同的目录名经 str.lower() 后相等。
    left, right = ("İ", "i\u0307") if os.name == "nt" else ("first", "second")
    root, other = tmp_path / left, tmp_path / right
    root.mkdir()
    other.mkdir()
    (other / "转交").mkdir()
    svc = FolderCreatorService()
    levels = ("转交", "复核")
    plan = svc.build_folder_paths(root, [levels])
    link = root / "转交"
    _link_directory(link, other / "转交")
    assert "根目录" in svc.build_folder_paths(root, [levels])[0].issue
    forged = FolderStructureItem(link / "复核", levels, destination=other.joinpath(*levels))
    for items in (
        plan,
        [FolderStructureItem(link / "复核", levels)],
        [forged],
        [FolderStructureItem(other / "越界", ("越界",))],
    ):
        assert not svc.create_folders(items, root=str(root)).success
        assert not other.joinpath(*levels).exists() and not (other / "越界").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows 默认卷的目录名比较规则")
@pytest.mark.parametrize(
    ("left", "right"), [("AΣ?部", "Aσ*部"), ("AΣ部", "Aς部"), ("İ", "i\u0307")]
)
def test_plan_matches_disk_spelling_before_creating_children(tmp_path, left, right):
    reference = tmp_path / "比对"
    expected_left = reference / left.replace("?", "_")
    expected_right = reference / right.replace("*", "_")
    expected_left.mkdir(parents=True)
    overlap = expected_right.exists()
    root = tmp_path / "本月"
    args = ["--root", str(root), "--levels", f"{left}/合同", "--levels", f"{right}/发票"]
    preview = invoke(*args)
    assert not root.exists()
    result = invoke(*args, "--yes")
    if overlap:
        assert preview.exit_code != 0 and "名称冲突" in preview.output
        assert result.exit_code != 0 and not root.exists()
    else:
        assert preview.exit_code == result.exit_code == 0
        assert (root / expected_left.name / "合同").is_dir()
        assert (root / expected_right.name / "发票").is_dir()
