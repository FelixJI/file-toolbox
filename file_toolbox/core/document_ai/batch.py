"""单批、按需启动的有界调度。只处理调用方已预览并批准的请求，不读取设置或决定。"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence, Set
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from threading import Event, Lock
from time import monotonic
from typing import Literal

from .errors import DocumentAIError, RequestCancelled, RequestTimeout, TemporaryServiceError

type Status = Literal["success", "shared", "hit", "failed", "cancelled", "skipped"]
type Cancel = Callable[[], bool]


@dataclass(frozen=True, slots=True)
class BatchLimits:
    workers: int
    max_requests: int
    retries: int = 0

    def __post_init__(self) -> None:
        if type(self.workers) is not int or not 1 <= self.workers <= 8:
            raise ValueError("并发数须为 1 至 8")
        if type(self.max_requests) is not int or self.max_requests < 1:
            raise ValueError("总请求预算须为正整数")
        if type(self.retries) is not int or not 0 <= self.retries <= 3:
            raise ValueError("单项重试次数须为 0 至 3")


@dataclass(frozen=True, slots=True, repr=False)
class BatchRequest[T]:
    """key 是仅在内存中比较的完整请求与上下文，不能用文件名或指纹单独代替。

    send 必须遵守单次授权且每次最多发送一次。current 检查调用方的文件快照与决定版本。
    load/save 只读写可重建的建议，须能被不同任务并发调用，不得修改人工决定。
    """

    key: tuple[str, ...]
    send: Callable[[Cancel], T]
    current: Callable[[], bool] = lambda: True
    load: Callable[[], T | None] | None = None
    save: Callable[[T], None] | None = None


@dataclass(frozen=True, slots=True)
class BatchResult[T]:
    status: Status
    attempts: int = 0
    value: T | None = field(default=None, repr=False)
    error: str = ""
    cache_warning: bool = False


def run_batch[T](
    requests: Sequence[BatchRequest[T]],
    limits: BatchLimits,
    *,
    skip: Set[int] = frozenset(),
    cancel: Cancel = lambda: False,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[BatchResult[T], ...]:
    """返回顺序与输入一致，跳过项不读缓存。仅同一批内合并相同请求。

    进度回调在调用线程执行。取消检查可从任一工作线程调用。每项成功即保存，
    不等待其余任务结束。发生未预期异常时停止其余任务并向上抛出。
    """
    work = tuple(requests)
    if any(i < 0 or i >= len(work) for i in skip):
        raise ValueError("跳过项超出批次范围")
    grouped: dict[tuple[str, ...], list[int]] = {}
    output: dict[int, BatchResult[T]] = {}
    for index, item in enumerate(work):
        if not item.key:
            raise ValueError("批次请求缺少上下文")
        if index in skip:
            output[index] = BatchResult("skipped")
        else:
            grouped.setdefault(item.key, []).append(index)

    stopped = Event()
    budget_lock = Lock()
    remaining = limits.max_requests

    def cancelled() -> bool:
        if not stopped.is_set() and cancel():
            stopped.set()
        return stopped.is_set()

    def execute(item: BatchRequest[T]) -> BatchResult[T]:
        nonlocal remaining
        attempts = 0
        warning = False
        while True:
            if cancelled():
                return BatchResult("cancelled", attempts)
            if not item.current():
                return BatchResult("failed", attempts, error="stale")
            if attempts == 0 and item.load is not None:
                try:
                    cached = item.load()
                except (OSError, ValueError, DocumentAIError):
                    warning = True
                else:
                    if cached is not None:
                        if cancelled():
                            return BatchResult("cancelled")
                        return BatchResult("hit", value=cached)
            if cancelled():
                return BatchResult("cancelled", attempts)
            with budget_lock:
                if not remaining:
                    return BatchResult("failed", attempts, error="budget")
                remaining -= 1
            attempts += 1
            try:
                value = item.send(cancelled)
            except RequestCancelled:
                stopped.set()
                return BatchResult("cancelled", attempts)
            except (TemporaryServiceError, RequestTimeout) as error:
                if attempts > limits.retries or remaining == 0:
                    return BatchResult("failed", attempts, error=error.code)
                deadline = monotonic() + 0.25 * 2 ** (attempts - 1)
                while not cancelled() and (delay := deadline - monotonic()) > 0:
                    stopped.wait(min(delay, 0.05))
                continue
            except DocumentAIError as error:
                return BatchResult("failed", attempts, error=error.code)
            except (OSError, ValueError):
                return BatchResult("failed", attempts, error="invalid_result")
            if cancelled():
                return BatchResult("cancelled", attempts)
            if not item.current():
                return BatchResult("failed", attempts, error="stale")
            if item.save is not None:
                try:
                    item.save(value)
                except (OSError, ValueError):
                    warning = True
            return BatchResult("success", attempts, value, cache_warning=warning)

    queue = deque(grouped.values())
    active: dict[Future[BatchResult[T]], list[int]] = {}
    with ThreadPoolExecutor(max_workers=limits.workers, thread_name_prefix="document-ai") as pool:
        try:
            while queue or active:
                while queue and len(active) < limits.workers and not cancelled():
                    indices = queue.popleft()
                    active[pool.submit(execute, work[indices[0]])] = indices
                if not active:
                    break
                done, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in done:
                    result = future.result()
                    for position, i in enumerate(active.pop(future)):
                        row = replace(result, attempts=0) if position else result
                        if position and row.status in ("success", "hit"):
                            row = replace(row, status="shared")
                        output[i] = row
                    if progress is not None:
                        progress(len(output), len(work))
        finally:
            stopped.set()
    # 已完成项可能在其余请求执行期间失效。交付时按原始条目逐一核对，包括共享项。
    for i, row in output.items():
        if row.status in ("success", "hit", "shared") and not work[i].current():
            output[i] = BatchResult("failed", row.attempts, error="stale")
    return tuple(output.get(i, BatchResult("cancelled")) for i in range(len(work)))
