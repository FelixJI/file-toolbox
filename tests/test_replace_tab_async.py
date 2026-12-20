"""replace_tab 异步化回归测试:预览/执行必须在后台线程执行,不阻塞 GUI 主线程。

背景(2026-08-19 用户日志,freeze_watchdog 三次转储):Word COM 的 Dispatch/Open
单次可达 30-45s,旧实现把 preview_replace/execute_replace 同步跑在 GUI 主线程,
主线程心跳停滞触发冻结转储(45.3s/36.1s/31.9s/41.1s)。
本文件锁定:service 调用发生在非主线程、_do_refresh_preview/_execute 立即返回。
"""

import threading
import time

import pytest

pytest.importorskip("PySide6.QtWidgets")


from pathlib import Path
from typing import Any

from PySide6.QtWidgets import QApplication, QMessageBox

from file_toolbox.core.batch_replace.types import ReplaceOperationType
from file_toolbox.gui.dialogs.replace_tab import ContentReplaceDialog

SIMPLE = ReplaceOperationType.SIMPLE_REPLACE.value


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _pump_until(app: QApplication, cond, timeout_s: float = 5.0) -> bool:
    """主线程泵送事件直到 cond() 为真;超时返回 False(不抛,由断言给出信息)。"""
    deadline = time.monotonic() + timeout_s
    while not cond():
        if time.monotonic() > deadline:
            return False
        app.processEvents()
        time.sleep(0.01)
    return True


class _RecordingService:
    """假 service:记录调用线程,可选阻塞;不触发真实 COM。"""

    def __init__(self, *, block: threading.Event | None = None):
        self.preview_threads: list[threading.Thread] = []
        self.execute_threads: list[threading.Thread] = []
        self.preview_calls = 0
        self.execute_calls = 0
        self.execute_kwargs: list[dict[str, Any]] = []
        self.preview_operations: list[list[dict[str, Any]]] = []
        self._block = block

    def validate_operations(self, operations):
        return True, ""

    def preview_replace(self, files, operations, cancel_check=None):
        self.preview_calls += 1
        self.preview_threads.append(threading.current_thread())
        self.preview_operations.append(list(operations))
        if self._block is not None:
            self._block.wait(10)
        return {f: {"match_count": 1, "status": "✓ 准备就绪"} for f in files}

    def execute_replace(self, files, operations, **kwargs):
        self.execute_calls += 1
        self.execute_threads.append(threading.current_thread())
        self.execute_kwargs.append(kwargs)
        if self._block is not None:
            self._block.wait(10)
        return len(files), 1, []

    def close(self) -> None:
        pass


def _make_dlg(app, svc) -> ContentReplaceDialog:
    dlg = ContentReplaceDialog()
    dlg._svc = svc
    return dlg


def _arm(dlg, tmp_path) -> Path:
    f = tmp_path / "a.txt"
    f.write_text("hello")
    dlg.selected_files = [f]
    dlg.operations = [{"type": SIMPLE, "params": {"find": "hello", "replace": "hi"}}]
    dlg._refresh_operation_list()
    dlg.ui.list_operations.setCurrentRow(0)
    return f


# ---------------------------------------------------------------------------
# 线程回归:service 调用必须离开 GUI 主线程
# ---------------------------------------------------------------------------


def test_preview_replace_runs_off_main_thread(app, tmp_path):
    """preview_replace 在非主线程执行,完成后预览表渲染。"""
    svc = _RecordingService()
    dlg = _make_dlg(app, svc)
    _arm(dlg, tmp_path)

    dlg._do_refresh_preview()
    rendered = _pump_until(
        app, lambda: svc.preview_calls > 0 and dlg.ui.table_preview.model().rowCount() == 1
    )
    assert rendered, "预览应完成并渲染表格"
    assert svc.preview_threads[0] is not threading.main_thread(), (
        "preview_replace 不得在 GUI 主线程执行(旧同步实现冻结主线程 30-45s)"
    )


def test_execute_replace_runs_off_main_thread(app, tmp_path, monkeypatch):
    """execute_replace 在非主线程执行,完成后弹完成提示。"""
    svc = _RecordingService()
    dlg = _make_dlg(app, svc)
    _arm(dlg, tmp_path)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    info_calls = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda *a, **k: info_calls.append(1) or QMessageBox.StandardButton.Ok,
    )

    dlg._execute()
    done = _pump_until(app, lambda: bool(info_calls))
    assert done, "执行完成后应弹完成提示"
    assert svc.execute_threads[0] is not threading.main_thread(), (
        "execute_replace 不得在 GUI 主线程执行(旧同步实现冻结主线程 30-45s)"
    )


def test_preview_returns_before_slow_service_finishes(app, tmp_path):
    """COM 慢调用(service 阻塞)期间,_do_refresh_preview 必须立即返回。

    用户可见症状即"主界面卡住":旧实现里该调用同步等待 service 完成。
    """
    block = threading.Event()
    svc = _RecordingService(block=block)
    dlg = _make_dlg(app, svc)
    _arm(dlg, tmp_path)

    t0 = time.monotonic()
    dlg._do_refresh_preview()
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0, f"_do_refresh_preview 阻塞了主线程 {elapsed:.1f}s"
    # 主线程在 service 未完成时仍活着:能继续泵送事件
    assert app.processEvents() is None

    block.set()
    assert _pump_until(app, lambda: dlg.ui.table_preview.model().rowCount() == 1)


def test_execute_returns_before_slow_service_finishes(app, tmp_path, monkeypatch):
    """同上,execute 路径。"""
    block = threading.Event()
    svc = _RecordingService(block=block)
    dlg = _make_dlg(app, svc)
    _arm(dlg, tmp_path)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    info_calls = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda *a, **k: info_calls.append(1) or QMessageBox.StandardButton.Ok,
    )

    t0 = time.monotonic()
    dlg._execute()
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0, f"_execute 阻塞了主线程 {elapsed:.1f}s"

    block.set()
    # 完成回调在主线程执行(弹完成框)。注:不能等 QThread 的 is_alive——PySide6
    # 的 QThread 线程是 threading 眼中的 dummy thread,is_alive() 不会变 False。
    assert _pump_until(app, lambda: bool(info_calls))


# ---------------------------------------------------------------------------
# 忙碌守卫 / 取消 / 失败恢复 / 安全停止
# ---------------------------------------------------------------------------


def test_refresh_while_busy_is_deferred_not_dropped(app, tmp_path):
    """忙碌期间的刷新请求被挂起而非丢弃:worker 结束后自动重跑一次。

    旧实现直接 return 丢弃重入(靠全按钮禁用保证不会有重入),预览会停留在
    旧操作集上;现在操作按钮不再禁用,变更必须反映到下一次预览。
    """
    block = threading.Event()
    svc = _RecordingService(block=block)
    dlg = _make_dlg(app, svc)
    _arm(dlg, tmp_path)

    dlg._do_refresh_preview()
    assert _pump_until(app, lambda: svc.preview_calls == 1)
    assert not dlg.ui.btn_execute.isEnabled(), "忙碌期间执行/手动刷新按钮应禁用"
    assert not dlg.ui.btn_cancel.isHidden(), "忙碌期间应显示取消按钮"

    dlg._do_refresh_preview()  # 忙碌 → 挂起为待刷新
    assert svc.preview_calls == 1, "忙碌期间不得并发启动第二个预览 worker"

    block.set()
    assert _pump_until(app, lambda: dlg.ui.table_preview.model().rowCount() == 1)
    assert _pump_until(app, lambda: svc.preview_calls == 2), "挂起的刷新应自动重跑"
    # 重跑的预览也要结束(queued 信号回到主线程)后,按钮才恢复
    assert _pump_until(app, lambda: dlg.worker is None and not dlg._preview_pending)
    assert dlg.ui.btn_execute.isEnabled(), "完成后按钮应恢复"
    assert dlg.ui.btn_cancel.isHidden()


def test_add_operation_allowed_while_preview_busy(app, tmp_path, monkeypatch):
    """回归(用户报告):预览运行期间必须仍能继续添加查找替换。

    旧实现 _add_operation → _do_refresh_preview → 全量 _set_ui_enabled(False),
    COM 预览单文件可达数十秒,期间添加/编辑/删除按钮全部禁用,无法连续添加。
    现在预览只禁用执行与手动刷新,添加立即入列,结束后用最新操作集重跑预览。
    """
    block = threading.Event()
    svc = _RecordingService(block=block)
    dlg = _make_dlg(app, svc)
    _arm(dlg, tmp_path)

    dlg._do_refresh_preview()
    assert _pump_until(app, lambda: svc.preview_calls == 1)

    for btn in (
        dlg.ui.btn_simple_replace,
        dlg.ui.btn_regex_replace,
        dlg.ui.btn_edit_operation,
        dlg.ui.btn_remove_operation,
        dlg.ui.btn_select_files,
    ):
        assert btn.isEnabled(), "预览进行中操作/文件按钮必须保持可用"

    monkeypatch.setattr(dlg, "_prompt_params", lambda t, e=None: {"find": "x", "replace": "y"})
    dlg._add_operation(SIMPLE)
    assert len(dlg.operations) == 2, "预览进行中添加的操作应立即入列"
    assert dlg.ui.list_operations.count() == 2

    block.set()
    # 无论防抖定时器先于还是后于 worker 结束触发,最终都会用两条操作重跑预览
    assert _pump_until(app, lambda: svc.preview_calls == 2)
    assert len(svc.preview_operations[1]) == 2, "重跑的预览应带上最新操作集"


def test_execute_skipped_while_preview_busy(app, tmp_path, monkeypatch):
    """预览运行期间点执行:直接返回,不弹确认框、不启动执行 worker。"""
    block = threading.Event()
    svc = _RecordingService(block=block)
    dlg = _make_dlg(app, svc)
    _arm(dlg, tmp_path)
    question_calls = []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *a, **k: question_calls.append(1) or QMessageBox.StandardButton.Yes,
    )

    dlg._do_refresh_preview()
    assert _pump_until(app, lambda: svc.preview_calls == 1)
    dlg._execute()
    assert question_calls == []
    assert svc.execute_calls == 0

    block.set()
    assert _pump_until(app, lambda: dlg.ui.table_preview.model().rowCount() == 1)


def test_preview_failure_shows_critical_and_restores(app, tmp_path, monkeypatch):
    """service 抛异常 → failed 信号 → critical 提示 + UI 恢复。"""

    class _FailingService(_RecordingService):
        def preview_replace(self, files, operations, cancel_check=None):
            self.preview_calls += 1
            self.preview_threads.append(threading.current_thread())
            raise RuntimeError("COM 服务器无响应")

    svc = _FailingService()
    dlg = _make_dlg(app, svc)
    _arm(dlg, tmp_path)
    critical_calls = []
    monkeypatch.setattr(
        QMessageBox,
        "critical",
        lambda *a, **k: critical_calls.append(1) or QMessageBox.StandardButton.Ok,
    )

    dlg._do_refresh_preview()
    assert _pump_until(app, lambda: bool(critical_calls) and dlg.worker is None), (
        "失败应弹 critical 提示,且线程在真实 finished 后释放"
    )
    assert dlg.ui.btn_execute.isEnabled()
    assert dlg.ui.progress_bar.isHidden()
    assert "已添加 1 个文件" in dlg.ui.label_status.text()


def test_cancel_requests_worker_cancel(app, tmp_path):
    """_on_cancel 对当前 worker 置取消标志(下一文件前生效)。"""
    block = threading.Event()
    svc = _RecordingService(block=block)
    dlg = _make_dlg(app, svc)
    _arm(dlg, tmp_path)

    dlg._do_refresh_preview()
    assert _pump_until(app, lambda: svc.preview_calls == 1)
    worker = dlg.worker
    assert worker is not None
    dlg._on_cancel()
    assert worker._cancel is True
    assert "取消" in dlg.ui.label_status.text()

    block.set()
    assert _pump_until(app, lambda: dlg.ui.table_preview.model().rowCount() == 1)


def test_execute_ok_marks_pending_before_modal_finish_race(app, tmp_path, monkeypatch):
    """模态完成框的嵌套事件循环先投递真实 finished:_preview_pending 必须已设置。

    回归:若 information 之后才置 _preview_pending,嵌套循环内消费 finished 时
    读不到标记,漏掉执行后的自动预览刷新,并污染下一任务的状态。
    """
    from PySide6.QtCore import QEventLoop, QTimer

    block = threading.Event()
    svc = _RecordingService(block=block)
    dlg = _make_dlg(app, svc)
    _arm(dlg, tmp_path)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    modal_ran = []

    def information(*a, **k):
        modal_ran.append(1)
        # 模态框嵌套事件循环:消费已排队的真实 finished(_on_worker_finished)
        loop = QEventLoop()
        poll = QTimer()
        poll.timeout.connect(lambda: loop.quit() if dlg.worker is None else None)
        poll.start(1)
        deadline = QTimer()
        deadline.setSingleShot(True)
        deadline.timeout.connect(loop.quit)
        deadline.start(5000)
        if dlg.worker is not None:
            loop.exec()
        assert dlg.worker is None, "模态循环必须等待真实 finished"
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(QMessageBox, "information", information)

    dlg._execute()
    block.set()  # worker 完成:execute_ok 与 finished 先后排队回主线程
    assert _pump_until(app, lambda: bool(modal_ran)), "执行完成后应弹完成提示"
    assert dlg.worker is None, "嵌套循环内消费的真实 finished 应已释放线程"
    assert dlg._preview_pending is False, "标记应已在嵌套 finished 中被消费"
    # 消费后的防抖重跑最终落到最新状态:预览自动执行一次
    assert _pump_until(app, lambda: svc.preview_calls == 1), "应自动重跑预览"


def test_execute_rechecks_busy_after_confirmation(app, tmp_path, monkeypatch):
    """确认框等待期间防抖预览可启动:Yes 返回后不得再启动执行 worker。"""
    block = threading.Event()
    svc = _RecordingService(block=block)
    dlg = _make_dlg(app, svc)
    _arm(dlg, tmp_path)

    def question(*a, **k):
        # 模态等待期间防抖到点:预览 worker 启动(真实路径)
        dlg._do_refresh_preview()
        assert _pump_until(app, lambda: svc.preview_calls == 1)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", question)
    info_calls = []
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda *a, **k: info_calls.append(1) or QMessageBox.StandardButton.Ok,
    )

    dlg._execute()

    assert svc.execute_calls == 0, "预览运行期间不得启动执行 worker"
    preview_worker = dlg.worker
    assert preview_worker is not None

    block.set()
    assert _pump_until(app, lambda: dlg.worker is None)
    assert info_calls == []


def test_stop_worker_cancels_without_terminate(app, tmp_path, monkeypatch):
    """_stop_worker:只协作取消,不 wait/terminate,不清引用(真实 finished 释放)。"""
    block = threading.Event()
    svc = _RecordingService(block=block)
    dlg = _make_dlg(app, svc)
    _arm(dlg, tmp_path)

    dlg._do_refresh_preview()
    assert _pump_until(app, lambda: svc.preview_calls == 1)
    worker = dlg.worker
    assert worker is not None
    terminated: list[int] = []
    waited: list[int] = []
    monkeypatch.setattr(worker, "terminate", lambda: terminated.append(1))
    monkeypatch.setattr(worker, "wait", lambda *a: waited.append(1) or True)

    dlg._stop_worker(150)  # block 未放行:旧实现会同步等待,这里必须立即返回
    assert terminated == [], "不得对 COM worker 调用 terminate"
    assert waited == [], "关闭清理不得同步等待 worker"
    assert worker._cancel is True, "应先请求协作式取消"
    assert dlg.worker is worker, "线程引用只能由真实 finished 释放"

    block.set()
    assert _pump_until(app, lambda: dlg.ui.table_preview.model().rowCount() == 1), (
        "释放后 worker 应正常完成"
    )
