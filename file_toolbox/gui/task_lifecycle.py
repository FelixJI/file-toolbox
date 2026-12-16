"""GUI 任务的结果、线程结束与异步关闭边界；业务结果仍由页面消费。"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from itertools import count

from PySide6.QtCore import QObject, QThread, QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QWidget


class TaskOutcome(StrEnum):
    SUCCEEDED = "已完成"
    PARTIAL = "部分失败"
    FAILED = "失败"
    CANCELLED = "已取消"
    CANCEL_UNCERTAIN = "取消影响未确认"
    UNCONFIRMED = "未确认结果"


@dataclass(frozen=True, slots=True)
class TaskSnapshot:
    """展示用的值，不引用页面、线程、信号或业务结果对象。"""

    sequence: int
    tool_id: str
    operation: str
    cancellable: bool
    current: int = 0
    total: int = 0
    detail: str = ""
    cancelling: bool = False
    outcome: TaskOutcome | None = None
    summary: str = ""
    warning: str = ""
    finished: bool = False

    @property
    def status(self) -> str:
        if self.finished:
            if self.outcome == TaskOutcome.SUCCEEDED and self.warning:
                return "完成（有警告）"
            return (self.outcome or TaskOutcome.UNCONFIRMED).value
        if self.cancelling:
            return "取消中"
        return "正在收尾" if self.outcome is not None else "运行中"

    @property
    def can_cancel(self) -> bool:
        return self.cancellable and not (self.cancelling or self.finished or self.outcome)


_sequence = count(1)  # 所有页面共享；每次 track 分配，不复用页面或 QThread 地址。


def cancellation_observed(sender: QObject | None) -> bool:
    """只有 worker 到达业务取消检查点才有此标记，不能以 cancel() 调用代替。"""
    return getattr(sender, "cancellation_observed", False) is True


class TaskLifecycle:
    """每个页面一个句柄，直到消费真实 finished 才允许下一轮任务。"""

    def __init__(self, owner: QWidget) -> None:
        self._owner = owner
        self.worker: QThread | None = None
        self.close_pending = False
        self._owner_closing = False
        self._on_owner_ready: Callable[[], None] | None = None
        self._session_observer: Callable[[TaskSnapshot], None] | None = None
        self._tool_id = ""
        self._snapshot: TaskSnapshot | None = None
        self._cancel_action: Callable[[], object] | None = None
        self._cancel_sent = False
        self._result_received = False
        # start 前观察缝(--selftest 驱动专用):track 是页面启动 worker 的唯一
        # 统一注册点,在此回调订阅可严格先于 worker.start(),消除"启动后才连接"
        # 的发射竞态(工作线程可能立即失败/立即清理告警)。正常 GUI 不设置
        # (默认 None,零开销);不引入全局 QThread 拦截框架。
        self.on_worker_tracked: Callable[[QThread], None] | None = None

    @property
    def closing(self) -> bool:
        return self.close_pending or self._owner_closing

    @property
    def busy(self) -> bool:
        return self.worker is not None or self.closing

    def observe_session(self, tool_id: str, observer: Callable[[TaskSnapshot], None]) -> None:
        """主窗口在惰性页面入栈前注册；所有会话通知由 GUI 线程发出。"""
        self._tool_id = tool_id
        self._session_observer = observer

    def track(
        self,
        worker: QThread,
        operation: str = "后台任务",
        *,
        cancel_action: Callable[[], object] | None = None,
    ) -> None:
        if self.busy:
            raise RuntimeError("上一任务尚未结束")
        self.worker = worker
        self._cancel_sent = False
        self._result_received = False
        if self._session_observer is not None:
            self._cancel_action = cancel_action
            self._publish(
                TaskSnapshot(
                    next(_sequence),
                    self._tool_id,
                    operation,
                    callable(getattr(worker, "cancel", None)),
                )
            )
        observer = self.on_worker_tracked
        if observer is not None:
            observer(worker)

    def accepts(self, sender: QObject | None) -> bool:
        # 页面也允许同步调用结果槽；真实信号必须来自当前任务。
        return sender is None or sender is self.worker

    def _publish(self, snapshot: TaskSnapshot) -> None:
        self._snapshot = snapshot if not snapshot.finished else None
        if self._session_observer is not None:
            self._session_observer(snapshot)

    def _observed_run(self, sender: QObject | None) -> TaskSnapshot | None:
        # 来自页面 QObject 槽的当前 worker 才能更新会话。接受同步直调的页面
        # 不会因此把测试调用或无发送者的回调算到任意一个活动批次。
        return self._snapshot if sender is not None and sender is self.worker else None

    def report_progress(
        self, sender: QObject | None, current: int, total: int, detail: str = ""
    ) -> None:
        if (run := self._observed_run(sender)) is not None and run.outcome is None:
            self._publish(replace(run, current=max(0, current), total=max(0, total), detail=detail))

    def report_result(
        self,
        sender: QObject | None,
        summary: str,
        *,
        success: bool = True,
        partial: bool = False,
        cancelled: bool = False,
        cancel_uncertain: bool = False,
    ) -> None:
        if sender is None or sender is not self.worker or self._result_received:
            return
        self._result_received = True  # 收尾取消门不依赖主窗口是否订阅。
        if (run := self._snapshot) is None:
            return
        if cancelled:
            outcome = TaskOutcome.CANCELLED
        elif cancel_uncertain:
            outcome = TaskOutcome.CANCEL_UNCERTAIN
        elif not success:
            outcome = TaskOutcome.FAILED
        elif partial:
            outcome = TaskOutcome.PARTIAL
        else:
            outcome = TaskOutcome.SUCCEEDED
        self._publish(replace(run, outcome=outcome, summary=summary))

    def report_warning(self, sender: QObject | None, message: str) -> None:
        if (run := self._observed_run(sender)) is not None:
            warning = f"{run.warning}\n{message}" if run.warning else message
            self._publish(replace(run, warning=warning))

    def finish(self, sender: QObject | None) -> bool:
        worker = self.worker
        if worker is None or sender is not worker:
            return False
        self.worker = None
        self._cancel_action = None
        self._cancel_sent = False
        self._result_received = False
        worker.deleteLater()
        if (run := self._snapshot) is not None:
            if run.outcome is None:
                run = replace(
                    run, outcome=TaskOutcome.UNCONFIRMED, summary="线程退出，未收到有效结果。"
                )
            self._publish(replace(run, finished=True))
        if self.close_pending:
            QTimer.singleShot(0, self._resume_close)
        return True

    def cancel_from_session(self, sequence: int) -> None:
        run = self._snapshot
        if self.closing or run is None or run.sequence != sequence or not run.can_cancel:
            return
        if self._cancel_action is None:
            self.cancel()
        else:
            self._cancel_action()  # 保留页面取消扫描/防抖预览时的清队列等语义。

    def cancel(self) -> bool:
        worker = self.worker
        cancel = getattr(worker, "cancel", None)
        if self._cancel_sent or self._result_received or not callable(cancel):
            return False
        self._cancel_sent = True
        cancel()
        if self.worker is worker and (run := self._snapshot) is not None and run.outcome is None:
            self._publish(replace(run, cancelling=True))
        return True

    def begin_owner_close(self, on_ready: Callable[[], None]) -> bool:
        """主窗口先封住新的业务入口，再等任务消费真正的 finished。"""
        self._owner_closing = True
        if self.worker is None and not self.close_pending:
            return False
        self._on_owner_ready = on_ready
        if self.worker is not None:
            self._request_worker_close()
        return True

    def defer_close(self, event: QCloseEvent) -> bool:
        if self.worker is None:
            return False
        self._request_worker_close()
        event.ignore()
        return True

    def _request_worker_close(self) -> None:
        if not self.close_pending:
            self.close_pending = True
            self.cancel()

    def _resume_close(self) -> None:
        self.close_pending = False
        ready = self._on_owner_ready
        self._on_owner_ready = None
        if ready is not None:
            ready()
        elif not self._owner_closing:
            self._owner.window().close()
