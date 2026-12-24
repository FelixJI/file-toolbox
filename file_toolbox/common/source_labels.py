"""同名材料在预览和结果中保留可辨认的来源，不改变实际读写的路径。"""

from collections.abc import Iterable
from pathlib import Path

from file_toolbox.common.path_map import PathMap


def source_labels(files: Iterable[Path]) -> PathMap[str]:
    """来源标签默认只取文件名;不同目录的同名文件用最少的尾部目录区分,不输出绝对路径。"""
    by_name: dict[str, list[Path]] = {}
    for fp in {str(f): f for f in files}.values():
        by_name.setdefault(fp.name, []).append(fp)
    labels = PathMap[str]()
    for paths in by_name.values():
        if len(paths) < 2:
            labels[paths[0]] = paths[0].name
            continue
        # 尾部完全相同才需要区分盘符或共享根。调换导入顺序不能改变来源标签。
        tails: dict[tuple[str, ...], list[Path]] = {}
        for path in paths:
            parts = path.parts[1:] if path.anchor else path.parts
            tails.setdefault(parts, []).append(path)
        depth = 1
        while depth < max(map(len, tails)) and len({tail[-depth:] for tail in tails}) < len(tails):
            depth += 1
        for tail, sources in tails.items():
            label = "/".join(tail[-depth:])
            for path in sources:
                if len(sources) == 1:
                    labels[path] = label
                else:
                    root = path.anchor.replace("\\", "/") or "相对路径"
                    labels[path] = f"[{root}] {label}"
    return labels
