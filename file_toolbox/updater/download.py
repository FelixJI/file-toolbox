"""把不可中断的 Velopack 下载隔离在一次性进程中，apply 始终留在主进程。"""

from __future__ import annotations

import multiprocessing
import time
from collections.abc import Callable
from multiprocessing.connection import Connection

import velopack

from file_toolbox.updater.coordinator import UpdateRequest

# SDK 超时包含整个传输，不能沿用检查小清单的短超时。
_DOWNLOAD_SECONDS = 15 * 60
_STALL_SECONDS = 90

# PyO3 对象不可 pickle。按 SDK 构造参数传递已确认候选，保留差量链和原始校验字段。
type _Asset = tuple[str, str, str, str, str, str, int, str, str]


def _asset(value: velopack.VelopackAsset) -> _Asset:
    return (
        value.PackageId,
        value.Version,
        value.Type,
        value.FileName,
        value.SHA1,
        value.SHA256,
        value.Size,
        value.NotesMarkdown,
        value.NotesHtml,
    )


def _download_in_child(
    output: Connection,
    source: str,
    target: _Asset,
    deltas: list[_Asset],
    downgrade: bool,
    base: _Asset | None,
) -> None:
    with output:
        try:
            update = velopack.UpdateInfo(
                velopack.VelopackAsset(*target),
                [velopack.VelopackAsset(*item) for item in deltas],
                downgrade,
                velopack.VelopackAsset(*base) if base else None,
            )
            manager = velopack.UpdateManager(
                velopack.HttpSource(source, velopack.HttpOptions([], _DOWNLOAD_SECONDS * 1000)),
                velopack.UpdateOptions(False, -1, "win"),
            )
            manager.download_updates(update, output.send)
        except Exception as error:
            output.send(str(error))
        else:
            output.send(None)


def download_update(
    source: str,
    update: velopack.UpdateInfo,
    request: UpdateRequest,
    progress: Callable[[int], None],
) -> None:
    """只在 SDK 明确成功且进程正常退出后返回，取消或超时先回收再允许重试。"""
    ctx = multiprocessing.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    with reader, writer:
        base = update.BaseRelease
        child = ctx.Process(
            target=_download_in_child,
            args=(
                writer,
                source,
                _asset(update.TargetFullRelease),
                [_asset(item) for item in update.DeltasToTarget],
                update.IsDowngrade,
                _asset(base) if base else None,
            ),
        )
        request.check_cancelled()
        child.start()
        try:
            writer.close()
            deadline = time.monotonic() + _STALL_SECONDS
            last = -1
            while True:
                request.check_cancelled()
                if time.monotonic() >= deadline:
                    raise TimeoutError("更新下载长时间无进度")
                if not reader.poll(0.1):
                    continue
                try:
                    message: object = reader.recv()
                except EOFError as error:
                    raise RuntimeError("更新下载进程异常退出") from error
                if message is None:
                    break
                if not isinstance(message, int):
                    raise RuntimeError(str(message))
                if message != last:
                    last = message
                    deadline = time.monotonic() + _STALL_SECONDS
                    progress(message)
            child.join(5)
            if child.exitcode != 0:
                raise RuntimeError("更新下载进程未正常退出")
        finally:
            if child.is_alive():
                child.kill()
            child.join()
            child.close()
