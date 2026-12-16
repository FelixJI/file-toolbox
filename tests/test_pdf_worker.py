"""PdfGenerateWorker 测试:正常完成、异常、取消。

mock PDFGeneratorService,不触发真实 COM/转换。
worker.run() 同步调用(不走 QThread.start,直接验证逻辑),用 Qt 信号收集结果。
"""

import pytest

# 用 QtWidgets 子模块做 importorskip(而非顶层 PySide6):后者只校验包可 import,
# 不触发 libEGL/libGL 原生库加载;真实 import QtWidgets 才会,缺库时应跳过而非收集失败。
pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtWidgets import QApplication  # noqa: E402

from file_toolbox.gui.workers.pdf_worker import PdfGenerateWorker  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class _FakeService:
    """假 service:记录调用,可控成功/失败。"""

    def __init__(self, results, error=None):
        self._results = results
        self._error = error
        self.closed = False
        self.batch_calls = []

    def batch_generate(
        self, files, config, progress_callback=None, cancel_check=None, *, on_output=None
    ):
        self.batch_calls.append((files, config, cancel_check))
        if self._error:
            raise self._error
        # 模拟进度回调
        total = len(files)
        for i in range(total):
            if cancel_check and cancel_check():
                break
            if progress_callback:
                progress_callback(i, total, f"处理 {i}")
        return self._results[: len(files)]  # 取消时可能截断

    def close(self, *, strict=False):
        self.closed = True


def _make_result(name, success=True, error=""):
    from pathlib import Path

    return {
        "source": Path(name),
        "output": Path(name + ".pdf"),
        "success": success,
        "error": error,
    }


def test_worker_emits_finished_ok_on_success(app):
    """正常完成 → finished_ok 信号带 results。"""
    results = [_make_result("a.docx"), _make_result("b.docx")]
    svc = _FakeService(results)
    worker = PdfGenerateWorker(
        svc, [__import__("pathlib").Path("a.docx"), __import__("pathlib").Path("b.docx")], {}
    )

    captured = {}
    worker.finished_ok.connect(lambda r: captured.setdefault("ok", r))
    worker.failed.connect(lambda m: captured.setdefault("fail", m))

    worker.run()  # 同步跑(不经 QThread.start)

    assert captured.get("ok") == results
    assert "fail" not in captured
    assert svc.closed is True


def test_worker_emits_failed_on_exception(app):
    """service 抛异常 → failed 信号。"""
    svc = _FakeService([], error=RuntimeError("boom"))
    worker = PdfGenerateWorker(svc, [__import__("pathlib").Path("a.docx")], {})

    captured = {}
    worker.finished_ok.connect(lambda r: captured.setdefault("ok", r))
    worker.failed.connect(lambda m: captured.setdefault("fail", m))

    worker.run()

    assert "boom" in captured.get("fail", "")
    assert "ok" not in captured
    assert svc.closed is True  # finally 仍 close


def test_worker_emits_progress(app):
    """进度回调 → progress 信号。"""
    from pathlib import Path

    results = [_make_result(f"f{i}.docx") for i in range(3)]
    svc = _FakeService(results)
    worker = PdfGenerateWorker(svc, [Path(f"f{i}.docx") for i in range(3)], {})

    progress_msgs = []
    worker.progress.connect(lambda c, t, m: progress_msgs.append((c, t, m)))

    worker.run()

    assert len(progress_msgs) == 3
    assert progress_msgs[0][1] == 3  # total


def test_worker_cancel_sets_flag(app):
    """cancel() 设标志;下次 cancel_check 触发时 batch_generate 内部 break。"""
    from pathlib import Path

    # 用真 cancel_check 逻辑验证:第二次检查时取消
    results = [_make_result(f"f{i}.docx") for i in range(3)]
    svc = _FakeService(results)
    files = [Path(f"f{i}.docx") for i in range(3)]
    worker = PdfGenerateWorker(svc, files, {})

    # 模拟用户在处理第一个文件后取消
    n = {"i": 0}

    def cancel_check():
        n["i"] += 1
        return n["i"] > 1

    # run 内部会用 self._cancel;这里直接验证 cancel() 设标志
    assert worker._cancel is False
    worker.cancel()
    assert worker._cancel is True


def test_worker_no_engine_precheck_dispatch(app, monkeypatch):
    """含 Office 文档的批处理:worker 在 batch_generate 前后都不做任何引擎 Dispatch。

    回归(Issue #123,旧实现必红):旧 worker.run() 先调 ensure_verified(),在
    持久缓存缺失/不一致时以 Word/KWPS 作套件代理真 Dispatch"验证"——双安装机器
    上生成前先冷启动两个 Office 进程再退出,随后实际转换又重新启动。新契约:
    验证专用 Dispatch 恒为 0,真实 Dispatch 只发生在转换器内部按需初始化。
    """
    from pathlib import Path
    from unittest.mock import MagicMock

    import win32com.client

    dispatch = MagicMock()
    monkeypatch.setattr(win32com.client, "Dispatch", dispatch)
    monkeypatch.setattr(win32com.client, "DispatchEx", dispatch)

    results = [_make_result("a.docx")]
    svc = _FakeService(results)  # 假 service 不触发真实转换,Dispatch 只可能来自预检
    worker = PdfGenerateWorker(svc, [Path("a.docx")], {})

    worker.run()

    assert dispatch.call_count == 0, "worker 不应做任何引擎预检 Dispatch"


# ---------- pythoncom 不可用(com_inited=False,覆盖 73-74) ----------


def test_worker_start_delivers_finished_ok_across_threads(app):
    """集成:真正 worker.start() 后台线程 → finished_ok 信号跨线程投递回主线程。

    覆盖真实 QThread 启动 + 跨线程信号传递路径(区别于同步 run() 测试)。用
    _FakeService 即时返回,worker 应快速完成并经 finished_ok(queued connection)
    把结果送到主线程的槽。用 slot 捕获 + worker.wait + processEvents 轮询投递。
    """
    from pathlib import Path

    results = [_make_result("a.docx"), _make_result("b.docx")]
    svc = _FakeService(results)
    worker = PdfGenerateWorker(svc, [Path("a.docx"), Path("b.docx")], {})

    captured = {}
    worker.finished_ok.connect(lambda r: captured.setdefault("ok", r))
    failed = []
    worker.failed.connect(lambda m: failed.append(m))

    worker.start()
    # 后台线程 run() 会 emit finished_ok(queued)然后返回;wait 阻塞至线程结束
    finished = worker.wait(5000)
    assert finished, "worker 未在 5s 内结束"
    # 跨线程 queued 信号需主线程事件循环处理;手动 flush
    app.processEvents()
    if "ok" not in captured:
        # 极少数情况需再多轮一次
        app.processEvents()

    assert captured.get("ok") == results, "finished_ok 应投递 service 返回值到主线程槽"
    assert failed == [], "不应触发 failed"
    assert svc.closed is True


def test_worker_start_delivers_failed_across_threads(app):
    """集成:worker.start() 异常路径 → failed 信号跨线程投递。"""
    from pathlib import Path

    svc = _FakeService([], error=RuntimeError("cross-thread boom"))
    worker = PdfGenerateWorker(svc, [Path("a.docx")], {})

    captured = {}
    worker.failed.connect(lambda m: captured.setdefault("fail", m))
    ok = []
    worker.finished_ok.connect(lambda r: ok.append(r))

    worker.start()
    assert worker.wait(5000), "worker 未在 5s 内结束"
    app.processEvents()
    if "fail" not in captured:
        app.processEvents()

    assert "cross-thread boom" in captured.get("fail", "")
    assert ok == []
    assert svc.closed is True  # finally 仍 close


# ---------- pythoncom 不可用(com_inited=False,覆盖 73-74) ----------


def test_worker_run_com_inited_false_when_pythoncom_import_fails(app, monkeypatch):
    """import pythoncom 抛 ImportError → com_inited=False,worker 仍正常完成
    (覆盖 73-74 的 except 分支)。

    通过在 sys.modules 注入会抛的占位,让 `import pythoncom` 触发 ImportError。
    """
    import builtins
    from pathlib import Path

    real_import = builtins.__import__

    def _import(name, *args, **kwargs):
        if name == "pythoncom":
            raise ImportError("simulated: no pywin32")
        return real_import(name, *args, **kwargs)

    # 防止已缓存的 pythoncom 模块被直接取用(import 会先查 sys.modules)
    monkeypatch.setattr(builtins, "__import__", _import)
    # 清掉可能存在的缓存,确保走 __import__ 抛错路径
    import sys

    monkeypatch.delitem(sys.modules, "pythoncom", raising=False)

    results = [_make_result("a.docx")]
    svc = _FakeService(results)
    worker = PdfGenerateWorker(svc, [Path("a.docx")], {})

    captured = {}
    worker.finished_ok.connect(lambda r: captured.setdefault("ok", r))
    worker.failed.connect(lambda m: captured.setdefault("fail", m))

    worker.run()  # 不应抛

    # pythoncom 不可用 → com_inited=False,跳过 CoUninitialize,但生成流程仍完成
    assert captured.get("ok") == results
    assert "fail" not in captured
    assert svc.closed is True


def test_cleanup_failure_keeps_completed_result_and_emits_warning(app):
    results = [_make_result("controlled.docx")]
    svc = _FakeService(results)
    close_calls = []

    def close(*, strict=False):
        close_calls.append(strict)
        raise RuntimeError("controlled cleanup failure")

    svc.close = close
    worker = PdfGenerateWorker(svc, [results[0]["source"]], {})
    captured = []
    failures = []
    warnings = []
    worker.finished_ok.connect(captured.append)
    worker.failed.connect(failures.append)
    worker.cleanup_warning.connect(warnings.append)
    worker.run()
    assert captured == [results]
    assert not failures
    assert close_calls == [True]
    assert len(warnings) == 1
    assert "输出保留" in warnings[0]
    assert "controlled cleanup failure" in warnings[0]


def test_generation_and_cleanup_failure_keep_distinct_signals(app):
    svc = _FakeService([])

    def generate(*args, **kwargs):
        raise RuntimeError("controlled generation failure")

    def close(*, strict=False):
        raise RuntimeError("controlled cleanup failure")

    svc.batch_generate = generate
    svc.close = close
    worker = PdfGenerateWorker(svc, [], {})
    failures, warnings = [], []
    worker.failed.connect(failures.append)
    worker.cleanup_warning.connect(warnings.append)
    worker.run()
    assert failures == ["controlled generation failure"]
    assert len(warnings) == 1 and "controlled cleanup failure" in warnings[0]


# ---------- F8:worker 线程必须重入主线程捕获的数据根 policy ----------


def test_worker_run_uses_captured_data_root_policy(app, monkeypatch, tmp_path):
    """F8 回归:后台线程内访问数据根/写设置必须命中构造时捕获的 GUI policy 根。

    ContextVar 不随线程继承:旧实现 worker 线程内 get_data_dir() 回落 CLI cwd
    policy,真实转换的引擎证据会写到 cwd/.file_toolbox(源码 full3 实际越出
    隔离根)。构造期在主线程设置 GUI policy、cwd 故意指向另一目录,后台线程
    内的读/写必须落在 policy 根,cwd 根不得出现任何文件。
    """
    from pathlib import Path

    from file_toolbox.common import settings
    from file_toolbox.common.paths import GuiDataRootPolicy, current_data_root, use_data_root_policy

    gui_root = tmp_path / "gui-root"
    cwd_root = tmp_path / "cwd-root"
    cwd_root.mkdir()
    monkeypatch.chdir(cwd_root)
    observed: dict[str, str] = {}

    class _PolicyProbeService(_FakeService):
        def batch_generate(
            self, files, config, progress_callback=None, cancel_check=None, *, on_output=None
        ):
            observed["data_root"] = str(current_data_root())
            settings.set("pdf_worker_probe", "written-in-worker")
            return self._results[: len(files)]

    results = [_make_result("a.docx")]
    svc = _PolicyProbeService(results)
    with use_data_root_policy(GuiDataRootPolicy(gui_root)):
        worker = PdfGenerateWorker(svc, [Path("a.docx")], {})

    worker.start()
    assert worker.wait(5000), "worker 未在 5s 内结束"
    app.processEvents()

    assert observed["data_root"] == str(gui_root / ".file_toolbox")
    assert (gui_root / ".file_toolbox" / "settings.json").is_file()
    assert not (cwd_root / ".file_toolbox").exists(), "worker 线程内的写入不得落到 cwd 根"
