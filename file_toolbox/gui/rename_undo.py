"""撤销前核对改名列表中的来源，撤销后只跟随确实移动的目录项。"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from file_toolbox.common.file_utils import path_spelling
from file_toolbox.common.path_map import PathMap


@dataclass(frozen=True)
class UndoSelection:
    matched: PathMap[Path]
    uncertain: list[Path]


def _actual(path: Path) -> str | None:
    try:
        if not path.is_symlink():
            return path_spelling(str(path.resolve(strict=True)))
    except (OSError, ValueError):
        pass
    return None


def match_selection(files: Iterable[Path], entries: Iterable[Path]) -> UndoSelection:
    """先按原拼写对应。只核实可能的目录别名、大小写或短名，独立硬链接不合并。"""
    current = {path_spelling(str(p)): p for p in entries if p.is_absolute()}
    matched = PathMap[Path]()
    uncertain: list[Path] = []
    if not current:
        return UndoSelection(matched, uncertain)
    leaves = {p.name.casefold() for p in current.values()}
    aliases: dict[str, list[Path]] = {}
    for path in files:
        source = current.get(path_spelling(str(path.absolute())))
        if source is not None:
            matched[path] = source
        elif path.name.casefold() in leaves or "~" in path.name:
            actual = _actual(path)
            if actual is None:
                uncertain.append(path)
            else:
                aliases.setdefault(actual, []).append(path)

    if aliases:
        candidates = {Path(key).name.casefold() for key in aliases}
        for source in current.values():
            if source.name.casefold() not in candidates:
                continue
            actual = _actual(source)
            if actual is not None:
                for path in aliases.get(actual, ()):
                    matched[path] = source
    return UndoSelection(matched, uncertain)


def restored_selection(
    files: list[Path], sources: UndoSelection, restored: Mapping[Path, Path]
) -> tuple[list[Path], int]:
    """已选的原名可能在撤销前是缺件。只合并已确认恢复的同一行，保留首次次序。"""
    changes = PathMap(
        (path, restored[source]) for path, source in sources.matched.items() if source in restored
    )
    if not changes:
        return files, 0
    other = match_selection((p for p in files if p not in changes), changes.values())
    seen: set[str] = set()
    updated: list[Path] = []
    for path in files:
        target = changes.get(path) or other.matched.get(path)
        if target is None:
            updated.append(path)
            continue
        key = str(target)
        if key in seen:
            continue
        seen.add(key)
        # 保持用户原来的相对目录。入口不同的行采用历史已实际恢复的目录。
        updated.append(
            path.with_name(target.name)
            if path.parent.absolute().parts == target.parent.parts
            else target
        )
    return updated, len(changes)
