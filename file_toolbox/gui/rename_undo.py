"""撤销前核对改名列表中的来源，撤销后只跟随确实移动的目录项。"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from file_toolbox.common.file_utils import ResolvedSpellings, folded_name, path_spelling
from file_toolbox.common.path_map import PathMap
from file_toolbox.core.rename_execution import RenameResult


@dataclass(frozen=True)
class UndoSelection:
    matched: PathMap[Path]
    uncertain: list[Path]
    aliases: PathMap[Path] = field(default_factory=PathMap)

    def checked(
        self, files: list[Path], outcome: RenameResult, blocked: set[str]
    ) -> "UndoSelection":
        """未选择已撤回的原件时，旧位置的占位行不可自动接收这份原件。"""
        uncertain = PathMap((p, None) for p in self.uncertain)
        claimed: set[str] = set()
        for path, source in self.matched.items():
            if source in outcome.successful:
                claimed.add(str(outcome.successful[source]))
            elif str(source) not in outcome.verified_in_place:
                # 锁或记录读取失败时可能完全没查过来源。只让已核实仍在原处的行继续。
                uncertain[path] = None
        others = (p for p in files if p not in self.matched and str(p) not in blocked)
        incoming = match_selection(others, outcome.successful.values())
        aliases = PathMap[Path]()
        for path in incoming.uncertain:
            uncertain[path] = None
        for path, target in incoming.matched.items():
            if str(target) in claimed and path not in uncertain:
                aliases[path] = target
            else:
                uncertain[path] = None
        return UndoSelection(self.matched, list(uncertain), aliases)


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
    leaves = {folded_name(p.name) for p in current.values()}
    spellings = ResolvedSpellings()
    aliases: dict[str, list[Path]] = {}
    by_name: dict[str, set[str]] = {}
    for path in files:
        source = current.get(path_spelling(str(path.absolute())))
        if source is not None:
            matched[path] = source
        elif folded_name(path.name) in leaves or "~" in path.name:
            actual = _actual(path)
            if actual is None:
                uncertain.append(path)
            else:
                key = spellings.key(actual)
                aliases.setdefault(key, []).append(path)
                by_name.setdefault(folded_name(Path(actual).name), set()).add(key)

    for source in current.values():
        candidates = by_name.get(folded_name(source.name))
        if not candidates:
            continue
        actual = _actual(source)
        if actual is not None:
            failed: set[str] = set()
            key = spellings.key(actual, register=False, uncertain=failed)
            for path in aliases.get(key, ()):
                matched[path] = source
            for unresolved in failed:
                uncertain.extend(aliases[unresolved])
            continue
        # 历史侧可能无法规范化，但核心仍能验证原件并完成撤销。仅排除确定不同的目录。
        for key in candidates:
            try:
                if not source.parent.samefile(Path(key).parent):
                    continue
            except (OSError, ValueError):
                pass
            uncertain.extend(aliases[key])
    uncertain = [p for p in PathMap((p, None) for p in uncertain) if p not in matched]
    return UndoSelection(matched, uncertain)


def restored_selection(
    files: list[Path], sources: UndoSelection, restored: Mapping[Path, Path], blocked: set[str]
) -> tuple[list[Path], int]:
    """已选的原名可能在撤销前是缺件。只合并已确认恢复的同一行，保留首次次序。"""
    changes = PathMap(
        (path, restored[source]) for path, source in sources.matched.items() if source in restored
    )
    if not changes:
        return files, 0
    seen: set[str] = set()
    updated: list[Path] = []
    for path in files:
        target = changes.get(path) or sources.aliases.get(path)
        if target is None:
            updated.append(path)
            continue
        key = str(target)
        if key in seen or key in blocked:
            continue
        seen.add(key)
        # 保持用户原来的相对目录。入口不同的行采用历史已实际恢复的目录。
        updated.append(
            path.with_name(target.name)
            if path.parent.absolute().parts == target.parent.parts
            else target
        )
    return updated, len(changes)
