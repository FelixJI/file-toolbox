"""按输入路径逐项关联计划和结果。"""

from collections.abc import Iterable, Iterator, MutableMapping
from pathlib import Path


class PathMap[T](MutableMapping[Path, T]):
    """保留 Path 接口和插入顺序，以原拼写区分输入。

    WindowsPath 的大小写比较可能把两个实际独立的目录（如 İ 和 i 加组合点）判为相同。
    这里只对应输入行，不做磁盘访问。路径别名的去重由导入负责，目标冲突由写入方检查。
    """

    def __init__(self, entries: Iterable[tuple[Path, T]] = ()) -> None:
        self._entries: dict[str, tuple[Path, T]] = {}
        for path, value in entries:
            self[path] = value

    def __getitem__(self, path: Path) -> T:
        return self._entries[str(path)][1]

    def __setitem__(self, path: Path, value: T) -> None:
        self._entries[str(path)] = (path, value)

    def __delitem__(self, path: Path) -> None:
        del self._entries[str(path)]

    def __iter__(self) -> Iterator[Path]:
        return (path for path, _ in self._entries.values())

    def __len__(self) -> int:
        return len(self._entries)

    def clear(self) -> None:
        # MutableMapping 默认循环 popitem，每次从头扫描，清空大批导入时会阻塞页面。
        self._entries.clear()
