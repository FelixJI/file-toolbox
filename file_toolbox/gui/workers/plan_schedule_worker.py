"""后台读取清单和生成排布，只有用户明确生成时才写入。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from os import stat_result
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QWidget

from file_toolbox.common.file_utils import verify_file_version
from file_toolbox.common.loggable import LoggableMixin
from file_toolbox.common.paths import current_data_root_policy, use_data_root_policy
from file_toolbox.core.plan_schedule import (
    PlanScheduleService,
    ScheduleOptions,
    SchedulePreview,
    ScheduleResult,
)


@dataclass(frozen=True)
class ScheduleInspection:
    """预览的业务内容、文件版本与预计去向。预估编号不占用文件名。"""

    preview: SchedulePreview
    source_stat: stat_result
    directory: str
    output: Path
    peak: tuple[int, date] | None


class SchedulePreviewWorker(QThread, LoggableMixin):
    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        svc: PlanScheduleService,
        input_path: Path,
        output: Path,
        options: ScheduleOptions,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._svc = svc
        self._input_path = input_path
        self._output = output
        self._options = options
        self._policy = current_data_root_policy()

    def run(self) -> None:
        try:
            with use_data_root_policy(self._policy):
                before = self._input_path.stat()
                preview = self._svc.preview(self._input_path, self._options)
                months = self._svc.plan(list(preview.items))
                result = ScheduleInspection(
                    preview,
                    before,
                    str(self._output.parent.resolve()),
                    self._svc.preview_output(self._output),
                    self._svc.peak_parallel(months),
                )
                verify_file_version(before, self._input_path.stat())
            self.finished_ok.emit(result)
        except Exception as e:
            self.logger.exception("清单预览失败: %s", self._input_path)
            self.failed.emit(str(e))


class PlanScheduleWorker(QThread, LoggableMixin):
    """开始排布后不提供取消，关闭时由页面等待 finished 收尾。"""

    progress = Signal(int, int, str)
    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        svc: PlanScheduleService,
        input_path: Path,
        output: Path,
        options: ScheduleOptions,
        parent: QWidget | None = None,
        *,
        expected: ScheduleInspection | None = None,
    ) -> None:
        super().__init__(parent)
        self._svc = svc
        self._input_path = input_path
        self._output = output
        self._options = options
        self._expected = expected
        self._policy = current_data_root_policy()

    def _generate(self) -> ScheduleResult:
        expected = self._expected
        if expected is None:
            return self._svc.generate(
                self._input_path,
                self._output,
                self._options,
                progress_callback=self.progress.emit,
            )
        verify_file_version(expected.source_stat, self._input_path.stat())
        fresh = self._svc.preview(self._input_path, self._options)
        verify_file_version(expected.source_stat, self._input_path.stat())
        if (
            fresh != expected.preview
            or str(self._output.parent.resolve()) != expected.directory
            or self.isInterruptionRequested()
        ):
            raise ValueError("清单或设置已变化，请重新预览")
        # 用刚核对的内容直接生成，避免验证和写入各自重新选表、取数。
        return self._svc.generate_preview(
            fresh, self._output, self._options.cell_mode, progress_callback=self.progress.emit
        )

    def run(self) -> None:
        try:
            self.logger.info("计划排布 worker 开始: %s", self._input_path)
            with use_data_root_policy(self._policy):
                result = self._generate()
            self.logger.info(
                "计划排布 worker 完成: success=%s items=%d", result.success, len(result.items)
            )
            self.finished_ok.emit(result)
        except Exception as e:
            self.logger.exception("计划排布 worker 异常: %s", self._input_path)
            self.failed.emit(str(e))
