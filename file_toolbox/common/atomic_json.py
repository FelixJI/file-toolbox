"""小型 JSON 文件的原子写入，读改写事务锁由调用方持有。"""

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def write_json_atomic(path: Path, data: object, *, indent: int | None = None) -> None:
    """在目标目录完成序列化再替换，失败只清理本次临时文件。"""
    temp: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temp = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=indent)
        os.replace(temp, path)
        temp = None
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
