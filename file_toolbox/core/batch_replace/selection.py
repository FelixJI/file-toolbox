"""批量替换先确认本批原件，再分配写入。入口改指不能使未选择的新件成为目标。"""

import contextlib
import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from os import stat_result
from os.path import samestat
from pathlib import Path

from file_toolbox.common.file_utils import (
    ResolvedSpellings,
    entry_in_directory,
    path_spelling,
    resolve_selection,
    resolved_entry,
    verify_file_version,
)
from file_toolbox.common.path_map import PathMap
from file_toolbox.core.batch_replace.types import PreviewBlock, PreviewVersion


@dataclass(eq=False)
class _Source:
    path: Path
    selected: stat_result | None
    bound_at: int = 0
    directory: stat_result | None = None
    origin: str | None = None
    target: Path | None = None
    key: str | None = None
    replacement: stat_result | None = None
    error: str = ""
    blocked: PreviewBlock | None = None
    first_entry: str | None = None

    @property
    def changed(self) -> bool:
        return self.replacement is not None

    def same_origin(self, other: "_Source", cancelled: Callable[[], bool]) -> bool:
        """仅在当前目标相同的行之间核对原目录项，末端的两个独立链接不能混淆。"""
        if self.bound_at != 1 or other.bound_at != 1:
            return False
        first = Path(self.origin) / self.path.name if self.origin else self.path
        second = Path(other.origin) / other.path.name if other.origin else other.path
        if str(first.absolute()) == str(second.absolute()):
            return True
        if self.target or other.target:
            first, second = self.target or first, other.target or second
            if str(first.absolute()) == str(second.absolute()):
                return True
        elif self.origin and other.origin:
            if self.origin != other.origin:
                return False
        elif str(self.path.parent.absolute()) != str(other.path.parent.absolute()):
            # 父目录暂时不能解析不代表有两个来源。用解析文件前登记的目录复核。
            if self.directory is None or other.directory is None:
                raise OSError("无法核对原目录")
            if not samestat(self.directory, other.directory):
                return False
            if self.path.name == other.path.name:
                return True
        # 同目录内的大小写别名和短文件名也可通向同一条目。不要跟随末端链接。
        if cancelled():
            raise InterruptedError("已取消核对入口")
        left = first.stat(follow_symlinks=False)
        if cancelled():
            raise InterruptedError("已取消核对入口")
        right = second.stat(follow_symlinks=False)
        return left.st_nlink == 1 and samestat(left, right)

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

    def block_directory(self) -> None:
        self.blocked = PreviewBlock.DIRECTORY_CHANGED
        self.error = self.blocked.value

    @property
    def issue(self) -> str:
        if not self.key and not self.error:
            return "选定时文件不存在或无法访问，请核对后重新预览"
        return self.error


@dataclass
class _Folder:
    name: str | None = None
    link_origin: Path | None = None
    directory: stat_result | None = None
    redirected: bool = False
    direct: bool = False


def _is_link(info: stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _absolute(path: Path) -> Path:
    absolute = path.absolute()
    if os.name == "nt":
        return Path(os.path.normpath(path_spelling(str(absolute))))
    return absolute


def _nearest_link(path: Path, cancelled: Callable[[], bool]) -> stat_result | None:
    """只在入口改指时核对实际经过的链接。外层目录也可能有另一种拼写。"""
    absolute = _absolute(path)
    for part in (absolute, *absolute.parents):
        if cancelled():
            raise InterruptedError("已取消核对入口")
        info = part.stat(follow_symlinks=False)
        if _is_link(info):
            return info
    return None


def _originals(sources: list[_Source], cancelled: Callable[[], bool]) -> dict[_Source, _Source]:
    """用选定时的原件找回同批归属。改指的入口不能占用新目标的独立选择。"""
    changed = [row for row in sources if row.changed]
    if not changed:
        return {}

    # 只对有改指的批次找同一原件。已核实的稳定路径优先，多硬链接仍按目录项分开。
    peers: dict[tuple[int, int], _Source] = {}
    earliest: dict[str, int] = {}
    for row in sources:
        if not row.key or row.changed:
            continue
        earliest[row.key] = min(earliest.get(row.key, row.bound_at), row.bound_at)
        info = row.selected
        if info and info.st_nlink == 1 and info.st_ino:
            peers.setdefault((info.st_dev, info.st_ino), row)

    owners: dict[_Source, _Source] = {}
    redirected: dict[str, list[tuple[stat_result | None, _Source]]] = {}
    for row in changed:
        owner = row
        info = row.selected
        if info and info.st_nlink == 1 and info.st_ino:
            owner = peers.setdefault((info.st_dev, info.st_ino), row)
        owners[row] = owner
        key = row.key
        # 入口可能恰好在解析结束和再次读取之间改指。按实际读到的新件查找本批其他入口。
        new = row.replacement
        if new and new.st_nlink == 1 and new.st_ino:
            peer = peers.get((new.st_dev, new.st_ino))
            if peer and not peer.changed:
                key = peer.key
        if key:
            try:
                link = _nearest_link(row.path, cancelled)
            except OSError:
                link = None
            redirected.setdefault(key, []).append((link, row))

    # 例如 R/J/x、D/J/x 都经过同一 J（D 指向 R）。登记第二项时 J 已改指，
    # 不能用第二个拼写把新件选进来。直接选中的新件没有走 J，应独立保留。
    for row in sources:
        if row.changed or not row.key or row.key not in redirected:
            continue
        try:
            via = _nearest_link(row.path, cancelled)
            for link, prior in redirected[row.key]:
                # 后来才恢复的重复入口不能替换已确认的原件。若新目标在同轮已有独立
                # 选定的版本，则保留该选择，仍按清单中的首次位置处理。
                if (
                    earliest[row.key] <= prior.bound_at
                    and link is not None
                    and not row.same_origin(prior, cancelled)
                    and (via is None or not samestat(link, via) or row.separately_selected(prior))
                ):
                    continue
                owners[row] = owners[prior]
                break
        except OSError:
            row.error = "无法核对原入口，请重新预览"
    return owners


class _LinkTargets:
    """按实际目录项暂存联接的初始指向，大小写、短名和间接引用沿用同一结果。"""

    def __init__(self, cancelled: Callable[[], bool], known: set[str]) -> None:
        self._cancelled = cancelled
        self._targets = PathMap[Path]()
        self._known = known

    def _check(self) -> None:
        if self._cancelled():
            raise InterruptedError

    def target(self, path: Path) -> Path | None:
        if path in self._targets:
            return self._targets[path]
        self._check()
        try:
            raw = path_spelling(os.readlink(path))
        except OSError:
            return None  # 普通目录或暂时离线的入口由后续位置核对处理。
        self._check()
        try:
            slot = resolved_entry(path, self._cancelled)
        except OSError:
            slot = None
        entry = Path(slot) if slot else path
        return self._targets.setdefault(entry, _absolute(entry.parent / raw))

    def _initial(self, path: Path) -> Path | None:
        # 联接也可能藏在普通分类目录之上。按目录展开首次目标，完成一个目标后
        # 再接回余下的相对路径。仅拒绝当前链上的环，允许再次经过已经走完的入口。
        current = Path(path.anchor)
        active = {str(path)}
        stack = [(path, iter(path.parts[1:]))]
        while stack:
            prefix, parts = stack[-1]
            for name in parts:
                current /= name
                if str(current) in self._known:
                    continue
                target = self.target(current)
                if target is None:
                    self._known.add(str(current))
                    continue
                if str(target) in active:
                    return None
                active.add(str(target))
                stack.append((target, iter(target.parts[1:])))
                current = Path(target.anchor)
                break
            else:
                active.remove(str(prefix))
                stack.pop()
        return current

    def observe(self, path: Path, *, shared: bool = True) -> Path | None:
        endpoint = self._initial(path) if shared else path
        if endpoint is None:
            return None
        self._check()
        try:
            actual = path.resolve(strict=True)
        except OSError:
            actual = None
        if str(endpoint) == str(path) or str(endpoint) == str(actual):
            return actual
        self._check()
        try:
            return endpoint.resolve(strict=True)
        except OSError:
            return endpoint


class SourceSelection:
    """保留写入前必须复核的版本。缺件补回时也要先登记版本，后合并别名。"""

    def __init__(
        self,
        versions: Mapping[Path, PreviewVersion] | None,
        cancel_check: Callable[[], bool] | None,
    ) -> None:
        self._guarded = bool(versions)
        self._cancel_check = cancel_check
        self._rows = PathMap[_Source]()
        self._groups = PathMap[list[stat_result]](
            (path, [info] if isinstance(info, stat_result) else [])
            for path, info in (versions or {}).items()
        )
        self._blocked = PathMap(
            (path, info)
            for path, info in (versions or {}).items()
            if isinstance(info, PreviewBlock)
        )

    def _cancelled(self) -> bool:
        return bool(self._cancel_check and self._cancel_check())

    def _folders(self, files: list[Path]) -> PathMap[_Folder]:
        # 先登记上层位置。四月和五月都可能有“档案→原始”，月份一旦
        # 改指，不能用另一种拼写引入五月，也不能吞掉独立选择的五月件。
        folders = PathMap[_Folder]()
        if len(files) < 2:
            return folders
        if len({str(path.parent.absolute()) for path in files}) == 1:
            # 单目录也须在读取首件前固定位置。首件可复用该目录，只需核对叶名。
            parent = files[0].parent
            # 当前工作目录已固定，沿用逐件登记顺序和原有的取消边界。
            if str(parent.absolute()) == str(Path.cwd()):
                return folders
            if self._cancelled() or all(self._groups.get(p) or p in self._blocked for p in files):
                return folders
            try:
                name = path_spelling(str(parent.resolve(strict=True)))
            except OSError:
                # 入口不允许解析全名时，先登记目录本身。不能退回逐件独立选定。
                if self._cancelled():
                    raise InterruptedError from None
                common = _Folder()
                with contextlib.suppress(OSError):
                    common.directory = parent.stat()
            else:
                common = _Folder(name=name, direct=name == str(parent.absolute()))
            for path in files:
                folders[path.parent] = common
            return folders
        anchors = PathMap[Path | None]()
        cwd = _absolute(Path.cwd())
        known = {str(part) for part in (cwd, *cwd.parents)}
        parents: set[str] = set()
        for path in files:
            folder = path.parent
            if folder in folders or self._groups.get(path) or path in self._blocked:
                continue
            folders[folder] = _Folder()
            parent = _absolute(folder).parent
            parents.add(str(parent))
            if str(parent) not in known:
                anchors[parent] = None
        targets = _LinkTargets(self._cancelled, known)
        for parent in anchors:
            anchors[parent] = targets.observe(parent, shared=len(parents) > 1)

        # 先固定联接最初的目标，再解析实际路径。两个不同的投递口可能都经“本月”
        # 抵达原件；“本月”改指后又可能恰好经过另一个独立选中的入口。
        links = PathMap[Path | None]()
        for folder, observed in folders.items():
            absolute = _absolute(folder)
            parent = anchors.get(absolute.parent) or absolute.parent
            path = parent / absolute.name
            if path not in links:
                links[path] = self._link_origin(path, anchors, targets)
            observed.link_origin = links[path]
        spellings = ResolvedSpellings(self._cancel_check)
        for folder, observed in folders.items():
            if self._cancelled():
                raise InterruptedError
            try:
                name = path_spelling(str(folder.resolve(strict=True)))
                observed.name = spellings.key(name)
            except OSError:
                if observed.link_origin is None:
                    continue
            if observed.link_origin is not None:
                original = path_spelling(str(observed.link_origin))
                if original != observed.name:
                    observed.name = original
                    observed.redirected = True

        for folder, observed in folders.items():
            if self._cancelled():
                raise InterruptedError
            try:
                source = Path(observed.name) if observed.redirected and observed.name else folder
                observed.directory = source.stat()
            except OSError:
                continue

        self._restore_redirected(folders, anchors)
        return folders

    def _link_origin(
        self, path: Path, anchors: PathMap[Path | None], targets: _LinkTargets
    ) -> Path | None:
        if path in anchors:
            return anchors[path]
        target = targets.target(path)
        if target is None:
            return None
        if target not in anchors:
            anchors[target] = targets.observe(target)
        return anchors[target]

    def _restore_redirected(self, folders: PathMap[_Folder], anchors: PathMap[Path | None]) -> None:
        # 恢复登记时的位置，只用于核对版本。实际写入仍必须复核用户原输入。
        moved = PathMap[Path]()
        for parent, anchor in anchors.items():
            if anchor is None or str(parent) == str(anchor):
                continue
            if self._cancelled():
                raise InterruptedError
            try:
                current = parent.stat()
            except OSError:
                moved[parent] = anchor
                continue
            if self._cancelled():
                raise InterruptedError
            try:
                if not samestat(current, anchor.stat()):
                    moved[parent] = anchor
            except OSError:
                moved[parent] = anchor

        if not moved:
            return
        for folder, observed in folders.items():
            absolute = _absolute(folder)
            anchor = moved.get(absolute.parent)
            if not anchor:
                continue
            observed.redirected = True
            source = anchor / absolute.name
            observed.directory = None
            if self._cancelled():
                raise InterruptedError
            try:
                source = source.resolve(strict=True)
            except OSError:
                observed.name = str(source)
                continue
            observed.name = path_spelling(str(source))
            if self._cancelled():
                raise InterruptedError
            try:
                observed.directory = source.stat()
            except OSError:
                continue

    def _capture(self, files: list[Path]) -> list[_Source]:
        try:
            folders = self._folders(files)
        except InterruptedError:
            return []

        for path in files:
            if path in self._rows:
                continue
            if block := self._blocked.get(path):
                self._rows[path] = _Source(path, None, error=block.value, blocked=block)
                continue
            if known := self._groups.get(path):
                self._rows[path] = _Source(path, known[0])
                continue
            if self._cancelled():
                return []
            folder = folders.get(path.parent)
            origin = folder.name if folder else None
            source = Path(origin) / path.name if origin else path
            target = None
            info = None
            try:
                entry = source.stat(follow_symlinks=False)
                if _is_link(entry):
                    # 首次跟随文件链接时同时登记目标。不让固定链接和原路径分别选中两版。
                    if self._cancelled():
                        return []
                    target = source.resolve(strict=True)
                    if self._cancelled():
                        return []
                    info = target.stat()
                else:
                    info = entry
            except OSError:
                pass  # 暂时离线，留给后面的恢复检查。
            row = _Source(
                path,
                info,
                bound_at=1,
                origin=origin,
                target=target,
                directory=folder.directory if folder else None,
            )
            if not self._rows and origin and info and target is None and folder and folder.direct:
                if self._cancelled():
                    return []
                # 叶名不可用时仍交由完整路径解析复核。
                with contextlib.suppress(OSError):
                    row.first_entry = entry_in_directory(Path(origin), path.name)
            if folder and not origin and folder.directory is None and info is not None:
                row.block_directory()
            elif info is None and folder and folder.redirected:
                self._lost_source(row, source)
            self._rows[path] = row
        return list(self._rows.values())

    def _lost_source(self, row: _Source, source: Path) -> None:
        # 原目录已下线，不能把改指后的同名件当作刚补齐的缺件。
        # 非严格解析只合并原入口的重复报告，不作为可写路径。
        if self._cancelled():
            return
        try:
            row.key = path_spelling(os.path.realpath(source))
        except OSError:
            row.key = str(source)
        row.block_directory()

    def _resolve(self, row: _Source, phase: int, late_lookup: Callable[[Path], str] | None) -> None:
        try:
            key = (
                late_lookup(row.path)
                if late_lookup
                else row.first_entry or resolve_selection(row.path, True, self._cancel_check)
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
            if row.origin is None and row.directory is not None:
                # 文件本身即使两次读取一致，也可能一直位于切换后的另一批目录。
                if self._cancelled():
                    return
                try:
                    same_folder = samestat(row.directory, row.path.parent.stat())
                except OSError:
                    same_folder = False
                if not same_folder:
                    row.block_directory()
                    return
            row.key = key
            row.error = ""
            if row.selected is None:
                if row.origin:
                    # 登记目录到首件读取之间也可能换月。补件须在原位置和入口同时可见。
                    if self._cancelled():
                        return
                    source = row.target or Path(row.origin) / row.path.name
                    try:
                        recovered = samestat(source.stat(), current)
                    except OSError:
                        recovered = False
                    if not recovered:
                        self._lost_source(row, source)
                        return
                row.selected = current
                row.bound_at = phase
            elif not samestat(row.selected, current):
                row.replacement = current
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
            missing = [row for row in sources if row.key is None and not row.blocked]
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
            key = (
                owner
                if owner.changed or owner.blocked and not owner.key
                else owner.key or str(owner.path.absolute())
            )
            kept = first.setdefault(key, row)
            if kept is not row:
                if row.path in self._groups:
                    self._groups.setdefault(kept.path, []).extend(self._groups[row.path])
                kept.share_version(owner)
        return [(row.path, row.issue) for row in first.values()]

    def selected(self, path: Path) -> PreviewVersion:
        row = self._rows[path]
        return row.blocked or row.selected

    def expected(self, path: Path) -> stat_result:
        versions = self._groups.get(path)
        if self._guarded and versions is None:
            raise OSError("文件不在已确认的预览中，请重新预览")
        row = self._rows[path]
        if row.blocked:
            raise OSError(row.blocked.value)
        if not versions:
            if row.selected is None:
                raise OSError("无法确认源文件版本，请重新预览")
            return row.selected
        first = versions[0]
        for other in versions[1:]:
            verify_file_version(first, other)
        return first
