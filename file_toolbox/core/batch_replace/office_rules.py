"""Office 批量替换。统一文档所有权、协作取消、保存统计与失败收尾。"""

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from os import stat_result
from pathlib import Path
from typing import Literal, Protocol

from file_toolbox.common.file_utils import verify_file_version
from file_toolbox.common.office_session import (
    ComSession,
    disable_screen_updating,
    dispose_office_app,
)
from file_toolbox.common.path_map import PathMap
from file_toolbox.core.batch_replace.types import OfficeBatchResult
from file_toolbox.core.office_capability import record_office_session_success


class _Document(Protocol):
    def Close(self, save_changes: bool, /) -> None: ...
    def Save(self) -> None: ...


@dataclass(slots=True)
class OfficeFile:
    """每次打开只接管一个文档。即使 Close 报错，调用方也不能再次关闭它。"""

    path: Path
    _result: OfficeBatchResult
    _cancel: Callable[[], bool] | None
    _timeout: float
    _expected: stat_result | None
    _started: float = field(default_factory=time.monotonic, init=False)
    _document: _Document | None = field(default=None, init=False)

    def check(self) -> None:
        if self._cancel and self._cancel():
            raise InterruptedError("已请求取消，当前 Office 调用返回后停止")
        if time.monotonic() - self._started > self._timeout:
            raise TimeoutError(f"Office 调用返回后超过 {self._timeout:g}s 协作时限，停止后续操作")

    def verify_source(self, *, need_stat: bool = False) -> stat_result | None:
        """批次可能长时间排队，在只读预检前和打开可写副本前分别复核。"""
        if self._expected is None and not need_stat:
            return None
        current = self.path.stat()
        verify_file_version(self._expected, current)
        return current

    def attach[T: _Document](self, document: T) -> T:
        assert self._document is None
        self._document = document
        self.check()
        return document

    def close(self) -> None:
        document, self._document = self._document, None
        if document is not None:
            try:
                document.Close(False)
            except (TimeoutError, InterruptedError):
                raise
            except Exception as error:
                raise RuntimeError(f"关闭文档失败（{error}）") from error

    def saved(self, count: int, target: Path | None = None) -> None:
        self._result["success_count"] += 1
        self._result["total_replacements"] += count
        if target is not None:
            self._result.setdefault("upgraded", PathMap[Path]())[self.path] = target

    def save(self, count: int) -> None:
        assert self._document is not None
        self._document.Save()
        # 保存成功后，后续关闭失败或取消不能抹掉已完成的计数。
        self.saved(count)
        self.close()
        self.check()


def run_office_batch(
    files: Sequence[Path],
    *,
    kind: Literal["word", "excel"],
    start: Callable[[str], object],
    process: Callable[[object, OfficeFile], None],
    timeout: float,
    cancel_check: Callable[[], bool] | None,
    file_progress_callback: Callable[[int], None] | None,
    source_stats: Mapping[Path, stat_result] | None,
) -> OfficeBatchResult:
    result: OfficeBatchResult = {"success_count": 0, "total_replacements": 0, "errors": []}
    if not files or (cancel_check and cancel_check()):
        return result

    name = "Word" if kind == "word" else "Excel"
    prog_id = f"{name}.Application"
    errors = result["errors"]
    stage = "COM初始化失败"
    try:
        with ComSession():
            app = None
            try:
                stage = f"无法启动{name}应用程序"
                app = start(prog_id)
                record_office_session_success(kind, "office")
                disable_screen_updating(app, prog_id)
                stage = f"{name}批量处理失败"
                for index, path in enumerate(files):
                    if file_progress_callback:
                        file_progress_callback(index)
                    if cancel_check and cancel_check():
                        break
                    expected = source_stats.get(path) if source_stats else None
                    file = OfficeFile(path, result, cancel_check, timeout, expected)
                    try:
                        file.verify_source()
                        process(app, file)
                    except (TimeoutError, InterruptedError) as error:
                        errors.append(f"{path}: {error}")
                        break
                    except Exception as error:
                        errors.append(f"{path}: {error}")
                    finally:
                        try:
                            file.close()
                        except Exception as error:
                            errors.append(f"{path}: {error}")
            except Exception as error:
                errors.append(f"{stage}: {error}")
            finally:
                try:
                    dispose_office_app(app, prog_id, raise_on_error=True)
                except Exception as error:
                    errors.append(f"{name}清理失败: {error}")
                app = None
                stage = "COM释放失败"
    except Exception as error:
        errors.append(f"{stage}: {error}")
    return result


def apply_office_rules(
    rules: Sequence[dict[str, object]],
    apply: Callable[[dict[str, object]], int],
    check: Callable[[], None],
) -> int:
    count = 0
    for index, rule in enumerate(rules, 1):
        check()
        try:
            count += apply(rule)
        except (TimeoutError, InterruptedError):
            raise
        except Exception as error:
            raise RuntimeError(f"第 {index} 条规则失败，当前文件未保存（{error}）") from error
    check()
    return count
