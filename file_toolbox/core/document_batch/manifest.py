"""带版本的 JSONL 清单；仅排他发布完整文件。"""

import errno
import json
import os
from collections.abc import Callable, Iterable
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile

from file_toolbox.core.rename_execution import rename_no_replace

from .models import RootMap, ScanRecord, ScanSummary, ScanTally
from .scanner import check_cancel

SCHEMA_VERSION = 1


def _line(write: Callable[[str], object], kind: str, data: dict[str, object]) -> None:
    row = {"schema_version": SCHEMA_VERSION, "type": kind, **data}
    write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def write_manifest(
    output: Path,
    roots: RootMap,
    records: Iterable[ScanRecord],
    *,
    cancel_check: Callable[[], bool] | None = None,
) -> ScanSummary:
    """显式写操作。目的目录须存在，且从不覆盖任何已有目录项。

    先收完扫描记录，以免在扫描根内创建本次输出的暂存文件而改变扫描结果。
    """
    output = output.absolute()
    if output.suffix.lower() != ".jsonl" or (os.name == "nt" and os.path.isreserved(output)):
        raise ValueError("输出须为有效的 .jsonl 文件名")
    if os.path.lexists(output):
        raise FileExistsError(errno.EEXIST, "输出已存在，不覆盖")
    if not output.parent.is_dir():
        raise ValueError("输出目录必须已存在")
    collected: list[ScanRecord] = []
    tally = ScanTally()
    for record in records:
        check_cancel(cancel_check)
        if record.source.root_id not in roots.paths:
            raise ValueError("清单记录引用了头部未声明的 root_id")
        collected.append(record)
        tally.add(record)
    summary = tally.summary()
    check_cancel(cancel_check)
    staging: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            errors="backslashreplace",  # 仍能用有效 JSON 表示 POSIX 非 UTF-8 文件名
            newline="\n",
            prefix=".file-toolbox-",
            dir=output.parent,
            delete=False,
        ) as stream:
            staging = Path(stream.name)
            _line(stream.write, "header", {"root_ids": list(roots.paths)})
            for record in collected:
                check_cancel(cancel_check)
                _line(stream.write, "entry", asdict(record))
            _line(stream.write, "summary", asdict(summary))
        check_cancel(cancel_check)
        rename_no_replace(staging, output)
        staging = None
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)
    return summary
