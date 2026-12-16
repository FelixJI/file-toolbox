"""CLI 预览、授权写入、非零退出和无 Qt/COM 契约。"""

import errno
import json
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from file_toolbox.cli import document_batch_cmd
from file_toolbox.cli import main as cli_main
from file_toolbox.core.document_batch import ScanCancelled, scanner

runner = CliRunner()


def _tree(root):
    return {
        p.relative_to(root).as_posix(): (None if p.is_dir() else p.read_bytes())
        for p in root.rglob("*")
    }


def test_real_entry_readonly_with_qt_and_com_imports_forbidden(tmp_path):
    root = tmp_path / "材料"
    root.mkdir()
    (root / "协议.pdf").write_bytes(b"fake content")
    before = _tree(tmp_path)
    no_optional_imports = """
import importlib.abc, runpy, sys
repo = sys.argv.pop(1)
sys.path.insert(0, repo)
blocked = ('PySide6', 'win32com', 'pythoncom', 'pywintypes', 'file_toolbox.gui')
attempts = []
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if any(fullname == prefix or fullname.startswith(prefix + '.') for prefix in blocked):
            attempts.append(fullname)
            raise ModuleNotFoundError(fullname)
sys.meta_path.insert(0, Guard())
try:
    runpy.run_module('file_toolbox', run_name='__main__')
finally:
    assert not attempts, attempts
"""
    repo = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            "-c",
            no_optional_imports,
            str(repo),
            "--",
            "document-batch",
            "--root",
            "sample=材料",
            "--output",
            "材料/manifest.jsonl",
        ],
        capture_output=True,
        cwd=tmp_path,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "协议.pdf" in proc.stdout and "成功 1" in proc.stdout
    assert _tree(tmp_path) == before  # cwd 下也没有 .file_toolbox 日志或输出


def test_cli_preview_and_write_protocol(tmp_path):
    (tmp_path / "合同_V2.pdf").write_bytes(b"private text")
    (tmp_path / "~$合同.docx").write_bytes(b"temporary")
    config = tmp_path / "rules.json"
    config.write_text(
        r'{"rules":[{"id":"name","target":"filename","pattern":"_(?P<version>V[0-9]+)"}]}',
        encoding="utf-8",
    )
    ignored = tmp_path / "out"
    ignored.mkdir()
    (ignored / "earlier.pdf").write_bytes(b"prior output")
    out = ignored / "scan.jsonl"
    args = [
        "document-batch",
        "--root",
        f"r={tmp_path}",
        "--rules",
        str(config),
        "--exclude",
        str(ignored),
    ]
    baseline = _tree(tmp_path)
    for options in ([], ["--output", str(out)]):
        preview = runner.invoke(cli_main.app, args + options)
        assert preview.exit_code == 0, preview.output
        assert (
            "预览" in preview.output
            and "V2" in preview.output
            and "earlier.pdf" not in preview.output
        )
        assert "记录 4: 成功 1, 跳过 3" in preview.output
        assert str(tmp_path) not in preview.output
        assert _tree(tmp_path) == baseline
    result = runner.invoke(cli_main.app, [*args, "--output", str(out), "--yes"])
    assert result.exit_code == 0, result.output
    assert "记录 4: 成功 1, 跳过 3" in result.output
    raw = out.read_text(encoding="utf-8")
    assert "private text" not in raw and str(tmp_path) not in raw
    rows = [json.loads(line) for line in raw.splitlines()]
    success = next(row for row in rows if row.get("status") == "ok")
    assert success["fields"]["version"]["selected"] == {"value": "V2", "source": "rule:name"}
    assert rows[-1]["records"] == 4
    repeated = runner.invoke(cli_main.app, [*args, "--output", str(out), "--yes"])
    assert repeated.exit_code == 1 and "不覆盖" in repeated.output
    assert out.read_text(encoding="utf-8") == raw


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ([], "显式根目录"),
        (["--root", "path"], "ID=目录"),
        (["--root", "x="], "ID=目录"),
        (["--root", "x=a", "--root", "x=b"], "不得重复"),
        (["--root", "非法=a"], "root_id"),
        (["--root", "x=a", "--yes"], "指定 --output"),
    ],
)
def test_cli_rejects_invalid_arguments(tmp_path, monkeypatch, options, reason):
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli_main.app, ["document-batch", *options])
    assert result.exit_code == 1 and reason in result.output
    assert not list(tmp_path.iterdir())


def test_cli_writes_accountable_partial_result_and_exits_nonzero(tmp_path, monkeypatch):
    inaccessible = tmp_path / "a.pdf"
    inaccessible.touch()
    (tmp_path / "b.pdf").write_bytes(b"accessible")
    actual_open = scanner._open_readonly

    def opener(path, flags):
        if Path(path) == inaccessible:
            raise PermissionError(errno.EACCES, "hidden path", path)
        return actual_open(path, flags)

    monkeypatch.setattr(scanner, "_open_readonly", opener)
    args = [
        "document-batch",
        "--root",
        f"scan={tmp_path}",
        "--root",
        f"offline={tmp_path / 'missing'}",
    ]
    preview = runner.invoke(cli_main.app, args)
    assert preview.exit_code == 1 and "无法访问路径" in preview.stderr
    out = tmp_path / "new.jsonl"
    result = runner.invoke(cli_main.app, [*args, "--yes", "--output", str(out)])
    assert result.exit_code == 1 and "无法读取文档" in result.stderr
    assert "errno=13" in result.stderr and "成功 1" in result.output
    raw = out.read_text(encoding="utf-8")
    assert "hidden path" not in raw and str(tmp_path) not in raw
    assert json.loads(raw.splitlines()[-1])["unavailable"] == 2


def test_cli_cancel_has_no_output(tmp_path, monkeypatch):
    def cancelled(*_args, **_kwargs):
        raise ScanCancelled

    monkeypatch.setattr(document_batch_cmd, "iter_scan", cancelled)
    result = runner.invoke(
        cli_main.app,
        [
            "document-batch",
            "--root",
            f"r={tmp_path}",
            "--output",
            str(tmp_path / "out.jsonl"),
            "--yes",
        ],
    )
    assert result.exit_code == 1 and "已取消" in result.stderr
    assert not list(tmp_path.iterdir())


def test_cli_main_bypasses_log_init_for_document_batch(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["file-toolbox", "document-batch", "--help"])
    original_hook = sys.excepthook
    try:
        with pytest.raises(SystemExit) as exit_info:
            cli_main.main()
    finally:
        # Typer installs its own hook when invoked in-process.
        sys.excepthook = original_hook
    assert exit_info.value.code == 0
    assert not list(tmp_path.iterdir())
