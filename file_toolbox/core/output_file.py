"""新输出先完整序列化,再以自动编号的名称排他提交。"""

import os
import sys
from collections.abc import Callable
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import IO

from file_toolbox.common.file_utils import path_spelling, preview_name_key
from file_toolbox.core.rename_execution import rename_no_replace


class OutputNumbers:
    """一次批处理内按原目标推进编号。只有成功占用后才跳过已用的号码。"""

    def __init__(self) -> None:
        self._next: dict[tuple[str, str], int] = {}

    def choose(
        self,
        output: Path,
        claim: Callable[[Path], bool],
        *,
        numbered_suffix: str | None = None,
    ) -> Path:
        suffix = output.suffix if numbered_suffix is None else numbered_suffix
        # WindowsPath 的忽略大小写比较可能合并实际不同的目录。独立名称各自从首选开始。
        key = (str(output), suffix)
        number = self._next.get(key, 0)
        while True:
            candidate = (
                output if number == 0 else output.with_name(f"{output.stem}_{number}{suffix}")
            )
            if claim(candidate):
                self._next[key] = number + 1
                return candidate
            number += 1


class OutputPreview:
    """仅在本次预览中预留候选名。不同原名也可能生成同一目标。"""

    def __init__(self, reserved: set[Path] | None = None) -> None:
        self._numbers = OutputNumbers()
        self._parents: dict[str, list[Path]] = {}
        self._reserved = {self._key(path) for path in reserved or ()}

    def _key(self, path: Path) -> tuple[str, str]:
        parent = path.parent.resolve()
        if sys.platform == "darwin":
            # POSIX realpath 可能保留用户输入的大小写。拼写相近且实际指向同一
            # 目录才共用预留名，不能把区分大小写卷上的两个独立目录合在一起。
            group = self._parents.setdefault(preview_name_key(str(parent)), [])
            for known in group:
                if str(parent) == str(known):
                    break
                try:
                    if parent.samefile(known):
                        parent = known
                        break
                except OSError:
                    continue  # 预览的目录可能尚未创建，此时保持各自的拼写。
            else:
                group.append(parent)
        return path_spelling(str(parent)), preview_name_key(path.name)

    def reserve(self, output: Path, *, numbered_suffix: str | None = None) -> Path:
        def available(candidate: Path) -> bool:
            if os.path.lexists(candidate):
                return False
            path = self._key(candidate)
            if path in self._reserved:
                return False
            self._reserved.add(path)
            return True

        return self._numbers.choose(output, available, numbered_suffix=numbered_suffix)


def commit_numbered_output(
    staging: Path,
    output: Path,
    *,
    numbered_suffix: str | None = None,
    numbers: OutputNumbers | None = None,
) -> Path:
    """排他提交。只在重名时可指定编号文件的后缀，保留用户的原始首选名称。"""

    def commit(candidate: Path) -> bool:
        try:
            rename_no_replace(staging, candidate)
        except FileExistsError:
            return False
        return True

    return (numbers or OutputNumbers()).choose(output, commit, numbered_suffix=numbered_suffix)


def write_numbered_output(
    output: Path, write: Callable[[IO[bytes]], object], *, numbers: OutputNumbers | None = None
) -> Path:
    """只返回已提交路径;冲突不覆盖,失败只清理本次独占创建的暂存文件。

    暂存文件与目标同目录,避免跨文件系统移动。序列化器只接收已打开的流,
    不会重开候选路径。提交复用平台排他 rename,不支持时明确失败。
    """
    return _write_staged(output, write, numbers or OutputNumbers())


def write_new_output(
    output: Path, write: Callable[[IO[bytes]], object], *, auto_number: bool = False
) -> Path:
    """排他提交新文件。已确定配对名称时，冲突须报告，不能单独更名。"""
    return _write_staged(output, write, OutputNumbers() if auto_number else None)


def _write_staged(
    output: Path, write: Callable[[IO[bytes]], object], numbers: OutputNumbers | None
) -> Path:
    output.parent.mkdir(parents=True, exist_ok=True)
    staging: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w+b", prefix=".file-toolbox-", dir=output.parent, delete=False
        ) as stream:
            staging = Path(stream.name)
            write(stream.file)
        if numbers is not None:
            return commit_numbered_output(staging, output, numbers=numbers)
        rename_no_replace(staging, output)
        return output
    except BaseException as error:
        try:
            if staging is not None:
                staging.unlink(missing_ok=True)
        except OSError as cleanup_error:
            detail = f"临时文件清理失败: {staging} ({cleanup_error})"
            if isinstance(error, Exception):
                raise OSError(f"{error}; {detail}") from error
            error.add_note(detail)
        raise
