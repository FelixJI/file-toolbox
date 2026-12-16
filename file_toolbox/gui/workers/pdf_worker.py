"""PDF 生成后台 worker(QThread)。

把 PDFGeneratorService.batch_generate 搬到后台线程,避免转换期间冻结 GUI。
worker 负责:
  - COM 线程初始化(pythoncom.CoInitialize/CoUninitialize,win32com 跨线程要求)
  - 批量生成(透传 cancel_check)
  - 信号回主线程:progress / finished_ok / failed

引擎策略(Issue #123 后):worker 不做任何"验证预检" Dispatch——注册表探测负责
展示识别,真实 Dispatch 的成功由转换器 `_init_office_app` 就地喂养引擎缓存;
纯图片/PDF 批处理天然不触碰 Office,含 Office 文档的批处理只按需 Dispatch 本次
文件类型所需应用,临时失败由转换器的 ProgID 回退兜底。

数据根(F8):ContextVar 不随线程继承——构造发生在 GUI 线程(便携数据根
policy 已生效),``run()`` 在后台线程执行,必须用构造时捕获的 policy 重新
进入上下文,否则引擎证据缓存会经 engine_cache→settings 落到线程默认的
cwd 根(源码运行越出隔离根,打包运行越到 HOME)。

参考 gui/updater_widget.py 的 QThread + Signal 模式。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QWidget

from file_toolbox.common.loggable import LoggableMixin
from file_toolbox.common.office_session import ComSession
from file_toolbox.common.operation_errors import HistorySaveError
from file_toolbox.common.paths import DataRootPolicy, current_data_root_policy, use_data_root_policy
from file_toolbox.core.pdf_sort.types import PdfFileVersion


class PdfGenerateWorker(QThread, LoggableMixin):
    """PDF 生成后台线程。

    信号(均跨线程安全投递回主线程):
      progress(int, int, str)  — (current, total, message)
      finished_ok(list)        — results: list[dict],每项 {source, output, success, error}
      failed(str)              — 错误信息(中文友好)

    用法(主线程):
      worker = PdfGenerateWorker(svc, files, config)
      worker.progress.connect(on_progress)
      worker.finished_ok.connect(on_done)
      worker.failed.connect(on_error)
      worker.start()
    """

    progress = Signal(int, int, str)
    finished_ok = Signal(list)
    failed = Signal(str)
    warning = Signal(str)
    cleanup_warning = Signal(str)

    def __init__(
        self,
        svc: Any,
        files: list[Path],
        config: dict[str, Any],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._svc = svc
        self._files = list(files)
        self._config = config
        self._cancel = False
        self.cancellation_observed = False
        self.output_versions: dict[int, PdfFileVersion | None] = {}
        # 在构造线程(GUI 线程)捕获数据根 policy 快照,run() 内重入(F8)
        self._data_root_policy: DataRootPolicy = current_data_root_policy()

    def cancel(self) -> None:
        """请求取消(下一个文件前生效)。"""
        self._cancel = True

    def _cancel_check(self) -> bool:
        self.cancellation_observed = self._cancel
        return self._cancel

    def _progress(self, current: int, total: int, message: str) -> None:
        # 核心回调的末尾“完成”表示批次退出，不表示每个文件都处理过。
        if not self.cancellation_observed:
            self.progress.emit(current, total, message)

    def _capture_output(self, path: Path, rows: tuple[int, ...]) -> None:
        version = PdfFileVersion.read(path)
        for row in rows:
            self.output_versions[row] = version

    def _generate(self) -> None:
        self.output_versions.clear()
        warning = ""
        try:
            results = self._svc.batch_generate(
                self._files,
                self._config,
                progress_callback=self._progress,
                cancel_check=self._cancel_check,
                on_output=self._capture_output,
            )
        except HistorySaveError as error:
            results = error.result
            warning = str(error)
            self.logger.warning("PDF 输出已保留；%s", warning)
        if self.cancellation_observed:
            self.progress.emit(len(results), len(self._files), "已停止处理后续文件")
        self.finished_ok.emit(results)
        if warning:
            self.warning.emit(warning)

    def run(self) -> None:  # noqa: D401 (QThread 命名)
        """结果先投递；同线程严格清理之后才真正 finished。"""
        outcome_emitted = False
        try:
            with ComSession(), use_data_root_policy(self._data_root_policy):
                try:
                    self.logger.info("PDF 生成 worker 开始 files=%d", len(self._files))
                    self._generate()
                    outcome_emitted = True
                except Exception as error:
                    self.logger.exception("PDF 生成 worker 异常 files=%d", len(self._files))
                    outcome_emitted = True
                    self.failed.emit(str(error))
                finally:
                    self._svc.close(strict=True)
        except Exception as error:
            self.logger.exception("PDF worker COM/资源释放失败")
            if outcome_emitted:
                self.cleanup_warning.emit(f"已完成的输出保留；资源清理失败: {error}")
            else:
                self.failed.emit(str(error))
