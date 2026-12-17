"""文档扫描的数据契约；物理根映射不进入清单。"""

import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Literal

_ROOT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def validate_root_id(root_id: str) -> None:
    if _ROOT_ID.fullmatch(root_id) is None:
        raise ValueError("root_id 须为 1–64 位 ASCII 字母、数字、下划线或连字符，以字母或数字起始")


def validate_native_parts(parts: list[str]) -> None:
    if os.name == "nt" and any(
        Path(part).name != part or os.path.isreserved(part) for part in parts
    ):
        raise ValueError("relative_path 含 Windows 保留名称或路径字符；请使用 / 分隔的根内相对路径")


_MAX_CATEGORY = 64


def validate_category(name: str) -> None:
    """分类是目标路径的单个目录名；拒绝分隔符、保留名、控制字符与工具内部名称。"""
    if not name or name != name.strip() or len(name) > _MAX_CATEGORY or not name.isprintable():
        raise ValueError("分类须为 1–64 位可见字符，且首尾无空白")
    if name in {".", ".."} or name.lower().startswith((".file_toolbox", ".ft-", ".file-toolbox-")):
        raise ValueError("分类不能使用工具内部或暂存名称")
    if any(char in name for char in '\\/:*?"<>|') or name.endswith("."):
        raise ValueError("分类不能含路径分隔符或 Windows 保留字符")
    if os.name == "nt" and (Path(name).name != name or os.path.isreserved(name)):
        raise ValueError("分类不能是 Windows 保留名称")


def normalize_scan_path(path: Path) -> Path:
    """统一根和排除路径；POSIX 先解释链接再解释其后的 `..`。"""
    if os.name == "nt":
        return Path(os.path.abspath(path))
    absolute = path.absolute()
    parts = absolute.parts
    if ".." not in parts:
        return absolute
    split = len(parts) - parts[::-1].index("..")
    prefix = Path(*parts[:split])
    try:
        # 用内核验证原前缀确实可遍历（如 file/.. 必须失败），再取得其物理路径。
        prefix.stat()
        resolved = prefix.resolve(strict=True)
    except OSError as error:
        raise ValueError("无法确认根目录或排除路径中的 ..；请直接指定可访问的明确路径") from error
    # 最后一个 .. 之后的部分不解引用，保留末级链接以供扫描时识别。
    return resolved.joinpath(*parts[split:])


def canonical_scan_location(path: Path) -> Path:
    """比较排除项时消除父目录别名，不解引用末级，也不改变实际扫描路径。"""
    try:
        return path.parent.resolve(strict=True) / path.name
    except OSError:
        # 普通不可访问路径仍交给扫描器按原路径列为不可访问。
        return path


@dataclass(frozen=True, order=True)
class SourceRef:
    """来源身份；与字节指纹独立。`.` 只用于根目录本身。"""

    root_id: str
    relative_path: str

    def __post_init__(self) -> None:
        validate_root_id(self.root_id)
        if self.relative_path != "." and any(
            part in {"", ".", ".."} or "\x00" in part for part in self.relative_path.split("/")
        ):
            raise ValueError("relative_path 须为规范的根内相对路径")


@dataclass(frozen=True, init=False, repr=False)
class RootMap:
    """显式 ID 到扫描位置的本地映射；可重新绑定，不随记录导出。"""

    paths: Mapping[str, Path]

    def __init__(self, roots: Mapping[str, Path]) -> None:
        if not roots:
            raise ValueError("至少需要一个显式根目录")
        for root_id in roots:
            validate_root_id(root_id)
        object.__setattr__(
            self,
            "paths",
            MappingProxyType({key: normalize_scan_path(roots[key]) for key in sorted(roots)}),
        )

    def path_for(self, source: SourceRef) -> Path:
        """仅恢复词法路径；消费者仍须复核链接、文件状态和内容。"""
        root = self.paths[source.root_id]
        if source.relative_path == ".":
            return root
        parts = source.relative_path.split("/")
        validate_native_parts(parts)
        return root.joinpath(*parts)


@dataclass(frozen=True)
class FieldCandidate:
    value: str
    source: str  # manual 或 rule:<id>


@dataclass(frozen=True)
class NamedField:
    selected: FieldCandidate
    candidates: tuple[FieldCandidate, ...]
    conflict: bool


@dataclass(frozen=True)
class ScanIssue:
    code: str
    message: str
    errno: int | None = None
    winerror: int | None = None


EntryType = Literal["file", "directory", "other", "unknown"]
ScanStatus = Literal["ok", "skipped", "unavailable", "changed"]


@dataclass(frozen=True)
class ScanRecord:
    source: SourceRef
    entry_type: EntryType
    status: ScanStatus
    issue: ScanIssue | None = None
    format: str | None = None
    size: int | None = None
    mtime_ns: int | None = None
    sha256: str | None = None
    fields: dict[str, NamedField] = field(default_factory=dict)


def group_by_content(records: Iterable[ScanRecord]) -> dict[str, tuple[ScanRecord, ...]]:
    """按有效 SHA-256 分组，保留每条原始记录和遍历顺序。"""
    groups: dict[str, list[ScanRecord]] = {}
    for record in records:
        if record.sha256 is not None:
            groups.setdefault(record.sha256, []).append(record)
    return {digest: tuple(items) for digest, items in groups.items()}


@dataclass(frozen=True)
class ScanSummary:
    records: int
    ok: int
    skipped: int
    unavailable: int
    changed: int
    content_groups: int
    duplicate_groups: int

    @property
    def failed(self) -> int:
        return self.unavailable + self.changed


class ScanTally:
    """按已交付记录更新不定总量进度；无需保留文件记录。"""

    def __init__(self) -> None:
        self._counts: dict[ScanStatus, int] = dict.fromkeys(
            ("ok", "skipped", "unavailable", "changed"), 0
        )
        self._groups: dict[str, int] = {}
        self._duplicate_groups = 0

    def add(self, record: ScanRecord) -> None:
        self._counts[record.status] += 1
        if record.sha256 is not None:
            count = self._groups.get(record.sha256, 0) + 1
            self._groups[record.sha256] = count
            if count == 2:
                self._duplicate_groups += 1

    def summary(self) -> ScanSummary:
        return ScanSummary(
            records=sum(self._counts.values()),
            ok=self._counts["ok"],
            skipped=self._counts["skipped"],
            unavailable=self._counts["unavailable"],
            changed=self._counts["changed"],
            content_groups=len(self._groups),
            duplicate_groups=self._duplicate_groups,
        )
