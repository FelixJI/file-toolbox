"""文档整理后台 worker（QThread）：与 CLI 共用同一扫描/审阅/导出核心。

页面只提交一个纯函数 job（接收 cancel_check 与 progress 回调），worker 负责
取消标志、``cancellation_observed`` 标记与异常转信号；不持有页面引用。

信号（均跨线程安全投递回主线程）：
  progress(int, int, str)  — (current, total, message)
  finished_ok(object)      — job 返回值；协作取消时为 None
  failed(str)              — 错误信息（中文友好，不含绝对路径）
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QWidget

from file_toolbox.common.loggable import LoggableMixin
from file_toolbox.core.document_ai import (
    AnalysisPreview,
    CredentialResolver,
    RequestCancelled,
    ServiceConfig,
    environment_credential,
    prepare_preview,
)
from file_toolbox.core.document_batch import (
    ExportConfig,
    NamingRules,
    ReviewReport,
    ReviewSession,
    RootMap,
    ScanCancelled,
    ScopeMode,
    SourceRef,
    request_checked,
)
from file_toolbox.core.document_batch.suggestions import (
    PreparedScope,
    SuggestionSet,
    build_scope,
    parse_suggestions,
)

Job = Callable[[Callable[[], bool], Callable[[int, int, str], None]], object]


def scope_job(
    roots: RootMap,
    report: ReviewReport,
    config: ExportConfig,
    selection: Sequence[SourceRef],
    mode: ScopeMode,
    service: ServiceConfig,
) -> Job:
    """只为显式选中项离线构建发送范围与预览；不联网。"""

    def run(
        cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]
    ) -> ScopeOutcome:
        prepared = build_scope(
            roots, report, config, selection, mode, service, cancel_check=cancel_check
        )
        preview = prepare_preview(service, prepared.scope)
        return ScopeOutcome(roots, config, service, prepared, preview)

    return run


def send_job(
    service: ServiceConfig,
    prepared: PreparedScope,
    preview: AnalysisPreview,
    roots: RootMap,
    credential_resolver: CredentialResolver = environment_credential,
) -> Job:
    """按用户确认过的预览发送一次并本地核验；任何失败不重发。

    发送前后都按扫描快照核对输入文件：请求期间被改写即丢弃本次建议，提示重扫。"""

    def run(
        cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]
    ) -> SendOutcome:
        result = request_checked(
            service,
            prepared,
            preview,
            roots,
            cancel=cancel_check,
            credential_resolver=credential_resolver,
        )
        return SendOutcome(parse_suggestions(result, prepared, roots), prepared)

    return run


def relation_compare_job(
    roots: RootMap, report: ReviewReport, before: SourceRef, after: SourceRef
) -> Job:
    """#193：为显式选中的 A → B 按需比较（重新读取字节，不信任旧缓存）；不联网。"""

    def run(cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]) -> object:
        progress(0, 1, "按需比较 A 与 B")
        comparison = ReviewSession().compare_sources(
            roots, report, before, after, cancel_check=cancel_check
        )
        progress(1, 1, "比较完成")
        return comparison

    return run


@dataclass(frozen=True, slots=True)
class ReviewOutcome:
    """扫描/审阅 job 的结果：来源根、规则与报告一起回传，页面不再自行拼装。"""

    roots: RootMap
    rules: NamingRules | None
    report: ReviewReport


@dataclass(frozen=True, slots=True)
class ScopeOutcome:
    """AI 发送范围 job 的结果：预览与其全部输入一起回传，页面确认后原样用于发送。"""

    roots: RootMap
    config: ExportConfig
    service: ServiceConfig
    prepared: PreparedScope
    preview: AnalysisPreview


@dataclass(frozen=True, slots=True)
class SendOutcome:
    suggestions: SuggestionSet
    prepared: PreparedScope


class DocumentBatchWorker(QThread, LoggableMixin):
    """后台执行扫描/审阅、导出计划或导出执行；协作取消沿用核心的 check_cancel。"""

    progress = Signal(int, int, str)
    finished_ok = Signal(object)
    failed = Signal(str)
    warning = Signal(str)

    def __init__(self, job: Job, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._job = job
        self._cancel = False
        self.cancellation_observed = False

    def cancel(self) -> None:
        """请求取消（下一个核心检查点生效）。"""
        self._cancel = True

    def _cancel_check(self) -> bool:
        # 只有核心真正到达检查点才算观察到取消；单纯调用 cancel() 不算。
        self.cancellation_observed = self._cancel
        return self._cancel

    def run(self) -> None:  # noqa: D401 (QThread 命名)
        """worker 入口（在后台线程执行）。"""
        try:
            self.logger.info("文档整理 worker 开始")
            self.finished_ok.emit(self._job(self._cancel_check, self.progress.emit))
        except (ScanCancelled, RequestCancelled) as error:
            # 扫描与 AI 请求的协作取消都是正常结果：不弹失败框，由页面按取消上报。
            self.cancellation_observed = True
            self.logger.info("文档整理 worker 已在取消检查点停止: %s", error)
            self.finished_ok.emit(None)
        except OSError as error:
            # 不泄露操作系统错误附带的绝对路径。
            self.logger.exception("文档整理 worker 读写失败")
            self.failed.emit(f"无法读写文件（{error.strerror or type(error).__name__}）")
        except Exception as e:  # noqa: BLE001 - 任意异常转 failed 信号
            self.logger.exception("文档整理 worker 异常")
            self.failed.emit(str(e))
