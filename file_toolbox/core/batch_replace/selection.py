"""批量替换先确认本批原件，再分配写入。入口改指不能使未选择的新件成为目标。"""

import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from os import stat_result
from os.path import samestat
from pathlib import Path

from file_toolbox.common.file_utils import (
    ResolvedSpellings,
    path_spelling,
    resolve_selection,
    verify_file_version,
)
from file_toolbox.common.path_map import PathMap


@dataclass(eq=False)
class _Source:
    path: Path
    selected: stat_result | None
    bound_at: int = 0
    directory: stat_result | None = None
    origin: str | None = None
    key: str | None = None
    changed: bool = False
    error: str = ""

    def same_origin(self, other: "_Source", cancelled: Callable[[], bool]) -> bool:
        """仅在当前目标相同的行之间核对原目录项，末端的两个独立链接不能混淆。"""
        if self.origin and other.origin:
            if self.origin != other.origin:
                return False
        elif self.bound_at == other.bound_at == 1:
            # 父目录暂时不能解析不代表有两个来源。用解析文件前登记的目录复核。
            if str(self.path.parent) != str(other.path.parent):
                if self.directory is None or other.directory is None:
                    raise OSError("无法核对原目录")
                if not samestat(self.directory, other.directory):
                    return False
        else:
            return False
        if self.path.name == other.path.name:
            return True
        # 同目录内的大小写别名和短文件名也可通向同一条目。不要跟随末端链接。
        if cancelled():
            raise InterruptedError("已取消核对入口")
        first = (Path(self.origin) / self.path.name if self.origin else self.path).stat(
            follow_symlinks=False
        )
        if cancelled():
            raise InterruptedError("已取消核对入口")
        second = (Path(other.origin) / other.path.name if other.origin else other.path).stat(
            follow_symlinks=False
        )
        return first.st_nlink == 1 and samestat(first, second)

    def separately_selected(self, other: "_Source") -> bool:
        # 确认过的不同原件，或改指前已分属两个目录的独立选择，不能因末段联接重合而消失。
        if not self.selected or not other.selected or samestat(self.selected, other.selected):
            return False
        if self.bound_at == other.bound_at == 0:
            return True
        return (
            self.directory is not None
            and other.directory is not None
            and not samestat(self.directory, other.directory)
        )

    def share_version(self, other: "_Source") -> None:
        """位置取清单首行，版本取最早核实的原件。之后才恢复的首行不能覆盖它。"""
        if other.selected is None:
            return
        try:
            verify_file_version(self.selected, other.selected)
        except OSError as exc:
            self.error = str(exc)
        if self.selected is None or other.bound_at < self.bound_at:
            self.selected = other.selected
            self.bound_at = other.bound_at

    @property
    def issue(self) -> str:
        if not self.key and not self.error:
            return "选定时文件不存在或无法访问，请核对后重新预览"
        return self.error


def _nearest_link(path: Path, cancelled: Callable[[], bool]) -> stat_result | None:
    """只在入口改指时核对实际经过的链接。外层目录也可能有另一种拼写。"""
    absolute = path.absolute()
    if os.name == "nt":
        absolute = Path(os.path.normpath(path_spelling(str(absolute))))
    for part in (absolute, *absolute.parents):
        if cancelled():
            raise InterruptedError("已取消核对入口")
        info = part.stat(follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            return info
    return None


def _originals(sources: list[_Source], cancelled: Callable[[], bool]) -> dict[_Source, _Source]:
    """用选定时的原件找回同批归属。改指的入口不能占用新目标的独立选择。"""
    changed = [row for row in sources if row.changed]
    if not changed:
        return {}

    # 只对有改指的批次找同一原件。已核实的稳定路径优先，多硬链接仍按目录项分开。
    peers: dict[tuple[int, int], _Source] = {}
    for row in sources:
        info = row.selected
        if info and row.key and not row.changed and info.st_nlink == 1 and info.st_ino:
            peers.setdefault((info.st_dev, info.st_ino), row)

    owners: dict[_Source, _Source] = {}
    redirected: dict[str, list[tuple[stat_result | None, _Source]]] = {}
    for row in changed:
        owner = row
        info = row.selected
        if info and info.st_nlink == 1 and info.st_ino:
            owner = peers.setdefault((info.st_dev, info.st_ino), row)
        owners[row] = owner
        if row.key:
            try:
                link = _nearest_link(row.path, cancelled)
            except OSError:
                link = None
            redirected.setdefault(row.key, []).append((link, row))

    # 例如 R/J/x、D/J/x 都经过同一 J（D 指向 R）。登记第二项时 J 已改指，
    # 不能用第二个拼写把新件选进来。直接选中的新件没有走 J，应独立保留。
    for row in sources:
        if row.changed or not row.key or row.key not in redirected:
            continue
        try:
            via = _nearest_link(row.path, cancelled)
            for link, prior in redirected[row.key]:
                if (
                    link is not None
                    and not row.same_origin(prior, cancelled)
                    and (via is None or not samestat(link, via) or row.separately_selected(prior))
                ):
                    continue
                owners[row] = owners[prior]
                break
        except OSError:
            row.error = "无法核对原入口，请重新预览"
    return owners


class SourceSelection:
    """保留写入前必须复核的版本。缺件补回时也要先登记版本，后合并别名。"""

    def __init__(
        self,
        versions: Mapping[Path, stat_result | None] | None,
        cancel_check: Callable[[], bool] | None,
    ) -> None:
        self._guarded = bool(versions)
        self._cancel_check = cancel_check
        self._rows = PathMap[_Source]()
        self._groups = PathMap[list[stat_result]](
            (path, [info] if info is not None else []) for path, info in (versions or {}).items()
        )

    def _cancelled(self) -> bool:
        return bool(self._cancel_check and self._cancel_check())

    def _capture(self, files: list[Path]) -> list[_Source]:
        # 先按接收顺序登记，不能因为更早的缺件待复核就推迟本件的版本确认。
        across = len({str(path.parent.absolute()) for path in files}) > 1
        parents = PathMap[str | None]()
        for path in files:
            if path in self._rows:
                continue
            if known := self._groups.get(path):
                self._rows[path] = _Source(path, known[0])
                continue
            if self._cancelled():
                return []
            # 跨目录提交时先记下实际父目录，从第一次选定的位置取得原件版本。
            # 两个入口先后看到不同文件，不能在换件后才推断它们是否本就通往同一目录。
            if across and path.parent not in parents:
                try:
                    parents[path.parent] = path_spelling(str(path.parent.resolve(strict=True)))
                except OSError:
                    parents[path.parent] = None
                if self._cancelled():
                    return []
            origin = parents.get(path.parent)
            source = Path(origin) / path.name if origin else path
            try:
                info = source.stat()
            except OSError:
                info = None
            self._rows[path] = _Source(path, info, bound_at=1, origin=origin)
        sources = list(self._rows.values())
        # 直接执行没有预览记录。解析可能跨越目录切换，先按每个实际输入目录保留一次观察。
        folders = PathMap[list[_Source]]()
        for row in sources:
            if row.bound_at == 1 and row.selected:
                folders.setdefault(row.path.parent, []).append(row)
        if len(folders) > 1:
            for folder, rows in folders.items():
                if self._cancelled():
                    return []
                try:
                    directory = folder.stat()
                except OSError:
                    continue
                for row in rows:
                    row.directory = directory
        return sources

    def _resolve(self, row: _Source, phase: int, late_lookup: Callable[[Path], str] | None) -> None:
        try:
            key = (
                late_lookup(row.path)
                if late_lookup
                else resolve_selection(row.path, True, self._cancel_check)
            )
        except OSError as exc:
            if late_lookup:
                row.error = str(exc)
            return
        if key is None or self._cancelled():
            return
        try:
            # 必须通过实际输入再次读取，联接可能在取得初始目录或完成解析后切换。
            current = row.path.stat()
            row.key = key
            row.error = ""
            if row.selected is None:
                row.selected = current
                row.bound_at = phase
            elif not samestat(row.selected, current):
                row.changed = True
                row.error = "选定后文件已变化，请重新预览"
        except OSError as exc:
            row.error = f"无法核对源文件: {exc}"

    def select(
        self, files: list[Path], late_lookup: Callable[[Path], str] | None = None
    ) -> list[tuple[Path, str]]:
        sources = self._capture(files)
        # 预览原件（0）和初选（1）先于任何解析。仅缺件需要下一轮复查。
        lookups: list[Callable[[Path], str] | None] = [None, None]
        if late_lookup:
            lookups.append(late_lookup)
        for phase, lookup in enumerate(lookups, start=2):
            missing = [row for row in sources if row.key is None]
            if not missing:
                break
            for row in missing:
                if self._cancelled():
                    return []
                self._resolve(row, phase, lookup)

        spellings = ResolvedSpellings(self._cancel_check)
        for row in sources:
            if row.key:
                if self._cancelled():
                    return []
                row.key = spellings.key(row.key)
        owners = _originals(sources, self._cancelled)
        first: dict[str | _Source, _Source] = {}
        for row in sources:
            owner = owners.get(row, row)
            # 无法回到旧件时保留单独一行。不能把仍指向新件的原拼写拿来当旧件键。
            key = owner if owner.changed else owner.key or str(owner.path.absolute())
            kept = first.setdefault(key, row)
            if kept is not row:
                if row.path in self._groups:
                    self._groups.setdefault(kept.path, []).extend(self._groups[row.path])
                kept.share_version(owner)
        return [(row.path, row.issue) for row in first.values()]

    def selected(self, path: Path) -> stat_result | None:
        return self._rows[path].selected

    def expected(self, path: Path) -> stat_result:
        versions = self._groups.get(path)
        if self._guarded and versions is None:
            raise OSError("文件不在已确认的预览中，请重新预览")
        row = self._rows[path]
        if not versions:
            if row.selected is None:
                raise OSError("无法确认源文件版本，请重新预览")
            return row.selected
        first = versions[0]
        for other in versions[1:]:
            verify_file_version(first, other)
        return first
