"""文档整理后台 worker（QThread）：与 CLI 共用同一扫描/审阅/导出核心。

页面只提交一个纯函数 job（接收 cancel_check 与 progress 回调），worker 负责
取消标志、``cancellation_observed`` 标记与异常转信号；不持有页面引用。

信号（均跨线程安全投递回主线程）：
  progress(int, int, str)  — (current, total, message)
  finished_ok(object)      — job 返回值；协作取消时为 None
  failed(str)              — 错误信息（中文友好，不含绝对路径）
"""

from __future__ import annotations

import stat
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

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
    iter_scan,
    load_rules,
    request_checked,
)
from file_toolbox.core.document_batch.resume import ResumePlan, resume_decisions
from file_toolbox.core.document_batch.scanner import ScanInventory, check_cancel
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


def _stale_document(
    roots: RootMap, report: ReviewReport, cancel_check: Callable[[], bool]
) -> SourceRef | None:
    """预览前快速检查已知材料。应用前由扫描器重新核对整个来源集合。"""
    for doc in report.documents:
        check_cancel(cancel_check)
        source = doc.scan.source
        try:
            info = roots.path_for(source).lstat()
        except OSError:
            return source
        if (
            not stat.S_ISREG(info.st_mode)
            or doc.scan.size is None
            or doc.scan.mtime_ns is None
            or info.st_size != doc.scan.size
            or info.st_mtime_ns != doc.scan.mtime_ns
        ):
            return source
    return None


@dataclass(frozen=True, slots=True)
class ResumeOutcome:
    """同时保留本次预览所用的报告和旧决定路径，供确认时复核。"""

    report: ReviewReport
    plan: ResumePlan
    path: Path


def resume_job(roots: RootMap, report: ReviewReport, path: Path) -> Job:
    """按当前扫描结果预览续审，只读旧决定。"""

    def run(
        cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]
    ) -> ResumeOutcome:
        progress(0, 1, "按旧决定预览续审")
        plan = resume_decisions(path, report, cancel_check=cancel_check)
        if _stale_document(roots, report, cancel_check) is not None:
            raise ValueError("有材料在扫描后已被修改、替换或无法读取；请重新扫描后再续审")
        progress(1, 1, "续审预览已生成")
        return ResumeOutcome(report, plan, path)

    return run


@dataclass(frozen=True, slots=True)
class ResumeConflict:
    source: SourceRef
    reason: str


def confirm_resume_job(
    roots: RootMap, rules: NamingRules | None, rules_path: Path | None, preview: ResumeOutcome
) -> Job:
    """重走扫描器的过滤和版本核对，不重复抽取正文、比较文档或生成导出计划。"""

    def run(
        cancel_check: Callable[[], bool], progress: Callable[[int, int, str], None]
    ) -> ResumeOutcome | ResumeConflict:
        expected = {doc.scan.source: doc.scan for doc in preview.report.documents}
        total = len(expected)
        progress(0, total, "正在核对续审材料")
        completed = 0
        exclude = (rules_path,) if rules_path else ()
        inventory = ScanInventory()
        for record in iter_scan(
            roots,
            rules=rules,
            exclude=exclude,
            cancel_check=cancel_check,
            inventory=inventory,
        ):
            if record.status == "skipped":
                continue
            if record.status != "ok":
                return ResumeConflict(record.source, "目前无法稳定读取")
            original = expected.pop(record.source, None)
            if original is None:
                return ResumeConflict(record.source, "是扫描后新增的材料")
            if record != original:
                return ResumeConflict(record.source, "在扫描后已被修改或替换")
            completed += 1
            if completed % 32 == 0:
                progress(completed, total, "正在核对续审材料")
        if expected:
            return ResumeConflict(next(iter(expected)), "已移走或不再参与此次扫描")
        check_cancel(cancel_check)
        progress(total, total, "正在核对命名规则和旧决定")
        if rules_path is not None and load_rules(rules_path) != rules:
            raise ValueError("命名规则在扫描后已改变，请重新扫描后再续审。")
        if (
            resume_decisions(preview.path, preview.report, cancel_check=cancel_check)
            != preview.plan
        ):
            raise ValueError("旧决定在预览后已改变，请重新选择并核对。")
        if changed := inventory.first_change(roots, exclude=exclude, cancel_check=cancel_check):
            return ResumeConflict(changed, "在确认期间发生了变化")
        check_cancel(cancel_check)
        return preview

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

    @property
    def cancel_requested(self) -> bool:
        return self._cancel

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
