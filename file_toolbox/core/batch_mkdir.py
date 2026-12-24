"""批量创建文件夹核心逻辑。解析 Excel 表格数据(Tab 分隔)、构建层级、处理冲突。"""

import os
import sys
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import ClassVar

from file_toolbox.common.history import JsonHistoryStore
from file_toolbox.common.loggable import LoggableMixin
from file_toolbox.common.operation_errors import preserve_history_result


class ConflictStrategy(Enum):
    """冲突处理策略"""

    SKIP = "skip"  # 跳过已存在
    MERGE = "merge"  # 合并(保留现有内容)
    CONFIRM = "confirm"  # 逐个确认


@dataclass
class FolderStructureItem:
    """文件夹结构项"""

    path: Path  # 完整路径
    levels: tuple[str, ...]  # 层级元组 (一级, 二级, 三级)
    exists: bool = False  # 是否已存在
    line: int = 0  # 表格行号或 --levels 顺序，从 1 开始
    issue: str = ""  # 层级或根目录不安全，需先更正整批计划
    blocked_by: Path | None = None  # 普通文件占位，按实际执行顺序处理
    duplicate_of: int | None = None
    destination: Path | None = None  # 预览时核对过的实际去向
    stop_line: int | None = None  # 在本行之前遇到的第一个文件占位
    created_with: int | None = None  # 前面创建子目录时已包含该目标

    @property
    def status(self) -> str:
        """两种入口共用的行状态。"""
        if self.issue:
            return "需更正"
        if self.duplicate_of is not None:
            return f"重复，见第 {self.duplicate_of} 行"
        if self.blocked_by is not None:
            return "文件占位"
        if self.created_with is not None:
            return f"随第 {self.created_with} 行创建"
        if self.exists:
            return "已存在"
        return "暂不创建" if self.stop_line is not None else "新建"

    @property
    def notice(self) -> str:
        if self.issue:
            return f"第 {self.line} 行，{self.issue}"
        if self.blocked_by is None or self.duplicate_of is not None:
            return ""
        detail = f"第 {self.line} 行，文件占位「{self.blocked_by}」。"
        if self.stop_line is not None:
            return detail + f"执行会先在第 {self.stop_line} 行停止，本行不处理。"
        return detail + "执行将在此停止，后续行不处理。请先改名。"


@dataclass
class CreateResult:
    """创建结果"""

    created_count: int  # 成功创建数量
    skipped_count: int  # 跳过数量
    total_count: int  # 总数量
    success: bool  # 是否成功
    error_message: str = ""  # 错误信息
    duplicate_count: int = 0
    kept_count: int = 0


@dataclass
class ValidationResult:
    """验证结果"""

    valid: bool  # 是否有效
    folder_structure: list[tuple[str, ...]]  # 文件夹结构
    invalid_folders: list[tuple[int, str]]  # 无效文件夹 (行号, 名称)
    error_message: str = ""  # 错误信息
    line_numbers: list[int] = field(default_factory=list)


def _blocking_file(path: Path) -> Path | None:
    """找到阻挡目标路径的文件，包括已存在的父级。"""
    while not path.is_dir():
        if path.exists():
            return path
        if path == path.parent:
            break
        path = path.parent
    return None


def _resolve_level(
    path: Path, parent: Path, parent_exists: bool, blocker: Path | None
) -> tuple[Path, bool, Path | None]:
    """解析已有目录和链接。不存在的层级沿用父级去向，执行时仍逐项复核。"""
    if parent_exists:
        if path.is_dir():
            return path.resolve(), True, None
        try:
            path.lstat()
        except FileNotFoundError:
            pass
        else:
            # 包括普通文件和断开的链接，不能把它们当作可新建的空位。
            return path.resolve(), False, path
    return parent / path.name, False, blocker


def _below_root(target: Path, root: Path) -> bool:
    # WindowsPath 的忽略大小写比较会把可独立存在的目录（如 İ 与 i + 组合点）视为相同。
    # 两边已按实际目录解析，边界只能按完整路径段逐字核对。
    depth = len(root.parts)
    return len(target.parts) > depth and target.parts[:depth] == root.parts


def _prefix_key(path: Path) -> str:
    # WindowsPath 对整个路径做 lower()，词尾的 Σ 会被转成 ς，偏离 Windows 文件名比较。
    if sys.platform == "win32":
        return os.path.normcase(str(path))
    # macOS 的 Path 按 POSIX 比较，默认卷却可能把大小写和组合字符不同的名称视为相同。
    if sys.platform == "darwin":
        return unicodedata.normalize("NFD", str(path)).casefold()
    return str(path)


def _effective_path(path: Path) -> Path:
    """解析到根路径中的最后一个 ..，避免递归创建被抵消的中间层，保留下游占位与断链。"""
    if ".." not in path.parts:
        return path
    parent = path if path.name == ".." else next(p for p in path.parents if p.name == "..")
    return parent.resolve() / path.relative_to(parent)


def _create_directory(path: Path) -> bool:
    """返回是否新建了目标目录；同名普通文件仍是创建失败。"""
    try:
        path.mkdir(parents=True)
    except FileExistsError:
        if not path.is_dir():
            raise
        return False
    return True


class FolderCreatorService(LoggableMixin):
    """文件夹创建服务"""

    # Windows不允许的文件名字符
    INVALID_CHARS: ClassVar[set[str]] = set('\\/:*?"<>|')

    def __init__(self, history_store: JsonHistoryStore | None = None) -> None:
        """初始化服务。

        Args:
            history_store: 历史存储;传入则在 create_folders 完成后记录一条 mkdir
                历史(形状与原 GUI 内联写入一致)。None 表示不记录(默认)。
        """
        self._history_store = history_store
        self.logger.info("FolderCreatorService 初始化完成")

    # ==================== 数据解析 ====================

    def parse_excel_table_data(self, text: str, *, keep_spaces: bool = False) -> ValidationResult:
        """
        解析Excel表格数据

        Args:
            text: 从Excel粘贴的文本(Tab分隔)
            keep_spaces: 规划前保留单元格原名，避免不同名称在去除空格后静默合并。

        Returns:
            ValidationResult: 验证结果
        """
        try:
            text = text.removeprefix("\ufeff")
            # 验证格式
            if not text.strip():
                return ValidationResult(
                    valid=False,
                    folder_structure=[],
                    invalid_folders=[],
                    error_message="请粘贴从Excel复制的表格数据",
                )

            if "\t" not in text:
                return ValidationResult(
                    valid=False,
                    folder_structure=[],
                    invalid_folders=[],
                    error_message="粘贴的内容不是有效的Excel表格数据（缺少Tab分隔符）",
                )

            # 解析数据
            lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            line_numbers = []
            folder_structure = []
            invalid_folders = []
            prev_row: list[str] = []
            for line_num, line in enumerate(lines, 1):
                if not line.strip():
                    continue
                cells = line.split("\t")
                current_row = []
                for i, cell in enumerate(cells):
                    name = cell.strip()
                    if name:
                        if any(char in self.INVALID_CHARS for char in name):
                            invalid_folders.append((line_num, name))
                        current_row.append(cell if keep_spaces else name)
                    elif i < len(prev_row):
                        current_row.append(prev_row[i])
                    elif any(value.strip() for value in cells[i + 1 :]):
                        # 缺少可继承的父级。保留缺口供规划定位，不能丢掉后面的名称。
                        current_row.append("")
                    else:
                        break

                # 保存当前行作为下一行的参考
                if current_row:
                    folder_structure.append(tuple(current_row))
                    line_numbers.append(line_num)
                    prev_row = current_row

            return ValidationResult(
                valid=True,
                folder_structure=folder_structure,
                line_numbers=line_numbers,
                invalid_folders=invalid_folders,
                error_message="",
            )

        except Exception as e:
            self.logger.error(f"解析表格数据失败: {e}")
            return ValidationResult(
                valid=False,
                folder_structure=[],
                invalid_folders=[],
                error_message=f"解析表格数据时出错: {e!s}",
            )

    # ==================== 路径构建 ====================

    def build_folder_paths(
        self,
        root_path: Path,
        folder_structure: list[tuple[str, ...]],
        *,
        transform: Callable[[str], str] | None = None,
        line_numbers: list[int] | None = None,
    ) -> list[FolderStructureItem]:
        """逐级规划，保留清理前的前缀以区分重复行和不同名称碰撞。"""
        if not root_path or not folder_structure:
            return []

        items: list[FolderStructureItem] = []
        # 同一个父目录只访问一次。创建前另行复核，不沿用预览时的存在状态。
        checked: dict[tuple[str, ...], tuple[Path, bool, Path | None]] = {}
        prefixes: dict[str, tuple[int, tuple[str, ...]]] = {}
        first_line: dict[tuple[str, ...], int] = {}
        root_issue = ""
        root_block = None
        root_exists = False
        try:
            effective_root = _effective_path(root_path)
            anchor = effective_root.resolve()
            root_exists = effective_root.is_dir()
            if not root_exists:
                root_block = _blocking_file(effective_root)
        except (OSError, ValueError) as exc:
            anchor = None
            root_issue = f"无法核对根目录 {root_path}，请检查路径和权限。({exc})"

        stop_line: int | None = None
        planned_parents: dict[tuple[str, ...], int] = {}
        for index, original in enumerate(folder_structure):
            line = line_numbers[index] if line_numbers else index + 1
            levels = tuple(transform(s) for s in original) if transform else original
            problem = self._level_problem(levels)
            # 非法绝对路径不能覆盖选定根目录，也不应触发对根外目标的读取。
            path = root_path if problem else root_path.joinpath(*levels)
            item = FolderStructureItem(path, levels, line=line, stop_line=stop_line)
            items.append(item)
            if problem or anchor is None:
                item.issue = problem or root_issue
                continue
            target, exists, item.blocked_by = anchor, root_exists, root_block
            current = effective_root
            try:
                for depth, level in enumerate(levels, 1):
                    current = current / level
                    if current.parts not in checked:
                        resolved, exists, block = _resolve_level(
                            current, target, exists, item.blocked_by
                        )
                        if not _below_root(resolved, anchor):
                            item.issue = (
                                f"「{current}」指向所选根目录之外或根目录本身，请更换目录。"
                            )
                            break
                        checked[current.parts] = resolved, exists, block
                        if (
                            depth < len(levels)
                            and stop_line is None
                            and not exists
                            and block is None
                        ):
                            planned_parents[resolved.parts] = line
                    target, exists, item.blocked_by = checked[current.parts]
                    source = original[:depth]
                    owner, previous = prefixes.setdefault(_prefix_key(target), (line, source))
                    if previous != source:
                        item.issue = (
                            f"名称冲突：「{'/'.join(source)}」与第 {owner} 行的「{'/'.join(previous)}」"
                            f"会合在「{current}」，请分别改名。"
                        )
                        break
                else:
                    item.exists = exists and item.blocked_by is None
                    item.destination = target
                    item.duplicate_of = first_line.get(target.parts)
                    first_line.setdefault(target.parts, line)
                    item.created_with = planned_parents.get(target.parts)
                    if stop_line is None and item.blocked_by is not None:
                        stop_line = line
            except (OSError, ValueError) as exc:
                item.issue = f"无法核对「{current}」，请检查目录和权限。({exc})"

        return items

    # ==================== 文件夹检查 ====================

    def check_existing_folders(self, items: list[FolderStructureItem]) -> set[Path]:
        """
        检查已存在的文件夹

        Args:
            items: 文件夹结构项列表

        Returns:
            已存在的文件夹路径集合
        """
        existing = set()
        for item in items:
            if item.exists:
                existing.add(item.path)
        return existing

    def count_existing_folders(self, items: list[FolderStructureItem]) -> int:
        """
        统计已存在的文件夹数量

        Args:
            items: 文件夹结构项列表

        Returns:
            已存在的文件夹数量
        """
        return sum(1 for item in items if item.exists)

    # ==================== 特殊字符处理 ====================

    def replace_special_chars(self, text: str, replacement: str = "_") -> str:
        """
        替换特殊字符

        Args:
            text: 原文本
            replacement: 替换字符(默认为下划线)

        Returns:
            替换后的文本
        """
        result = text
        for char in self.INVALID_CHARS:
            result = result.replace(char, replacement)
        return result

    def remove_special_chars(self, text: str) -> str:
        """
        删除特殊字符

        Args:
            text: 原文本

        Returns:
            删除特殊字符后的文本
        """
        result = text
        for char in self.INVALID_CHARS:
            result = result.replace(char, "")
        return result

    def validate_folder_name(self, name: str) -> bool:
        """
        验证文件夹名称是否有效

        Args:
            name: 文件夹名称

        Returns:
            是否有效
        """
        return bool(
            name.strip()
            and not name.endswith((".", " "))
            and not any(c in self.INVALID_CHARS or ord(c) < 32 for c in name)
            and not (os.name == "nt" and os.path.isreserved(name))
        )

    def _level_problem(self, levels: tuple[str, ...]) -> str:
        if not levels:
            return "文件夹层级为空，请填写名称。"
        for index, name in enumerate(levels, 1):
            if self.validate_folder_name(name):
                continue
            if not name.strip():
                return f"第 {index} 级为空，请补全名称。"
            if name in (".", ".."):
                return f"「{name}」会改变目标层级，不能用作根目录下的文件夹名。"
            if name.endswith((".", " ")):
                return f"「{name}」以点或空格结尾，可能与其他目录重名，请修改。"
            return f"「{name}」含非法字符或使用了保留名称，请修改。"
        return ""

    def _check_planned_item(self, item: FolderStructureItem, root: str | None, path: Path) -> str:
        """拒绝未核对的层级和不再通向原目标的目录，仍按实际存在状态创建或合并。"""
        # 直接调用方也能构造带 destination 的结构项，不能用它代替实际根边界检查。
        if len(item.path.parents) < len(item.levels):
            return "路径与层级不符，请重新预览。"
        base = Path(root) if root is not None else item.path.parents[len(item.levels) - 1]
        if base.joinpath(*item.levels).parts != item.path.parts:
            return "路径与选定的根目录或层级不符，请重新预览。"
        target = path.resolve()
        if not _below_root(target, _effective_path(base).resolve()):
            return "路径超出根目录，请重新预览。"
        if item.destination is not None and target.parts != item.destination.parts:
            return "目录指向在预览后改变，请检查根目录和链接并重新预览。"
        return ""

    # ==================== 文件夹创建 ====================

    def create_folders(
        self,
        items: list[FolderStructureItem],
        strategy: ConflictStrategy = ConflictStrategy.MERGE,
        skip_callback: Callable[[FolderStructureItem], bool] | None = None,
        root: str | None = None,
        structure_count: int | None = None,
    ) -> CreateResult:
        """
        批量创建文件夹

        Args:
            items: 文件夹结构项列表
            strategy: 冲突处理策略
            skip_callback: 跳过回调函数(用于逐个确认), 返回True表示跳过
            root: 选定的根目录，传入时与计划核对并记录历史
            structure_count: 结构数量(仅历史记录用;None 时记 0,保持旧调用兼容)

        Returns:
            创建结果
        """
        created_count = 0
        skipped_count = 0
        total_count = len(items)
        duplicate_count = 0
        kept_count = 0
        handled: set[tuple[str, ...]] = set()
        try:
            # 输入自身的歧义必须先在清单中改正。文件占位和实际读写错误仍逐行处理。
            for index, item in enumerate(items, 1):
                problem = item.issue or self._level_problem(item.levels)
                if problem:
                    return CreateResult(
                        0,
                        0,
                        total_count,
                        False,
                        f"第 {item.line or index} 行，{problem} 未创建任何目录。",
                    )

            for index, item in enumerate(items, 1):
                if item.path.parts in handled:
                    duplicate_count += 1
                    continue
                problem = ""
                target = item.path
                try:
                    target = _effective_path(item.path)
                    problem = self._check_planned_item(item, root, target)
                    if problem:
                        raise OSError(problem)
                    created = _create_directory(target)
                except (OSError, ValueError) as e:
                    self.logger.error(f"创建文件夹失败: {item.path}, {e}")
                    detail = str(e)
                    if not problem:
                        try:
                            blocker = _blocking_file(target)
                        except (OSError, ValueError) as check_error:
                            detail += f"（另无法检查占位：{check_error}）"
                        else:
                            if blocker is not None:
                                detail = f"文件占位「{blocker}」，请更改该行名称。"
                    result = CreateResult(
                        created_count,
                        skipped_count,
                        total_count,
                        False,
                        f"创建文件夹失败: 第 {item.line or index} 行「{item.path}」\n{detail}\n"
                        f"后续未处理 {total_count - index} 行。已完成的目录已保留，可更正后重试。",
                    )
                    break

                handled.add(item.path.parts)
                if created:
                    created_count += 1
                    self.logger.info(f"创建文件夹: {item.path}")
                elif strategy == ConflictStrategy.SKIP or (
                    strategy == ConflictStrategy.CONFIRM
                    and skip_callback
                    and skip_callback(replace(item, exists=True))
                ):
                    skipped_count += 1
                    self.logger.info(f"跳过已存在文件夹: {item.path}")
                else:
                    kept_count += 1
                    self.logger.info(f"保留已存在文件夹: {item.path}")
            else:
                result = CreateResult(created_count, skipped_count, total_count, True)

        except Exception as e:
            self.logger.error(f"批量创建文件夹失败: {e}")
            result = CreateResult(
                created_count,
                skipped_count,
                total_count,
                False,
                f"批量创建文件夹时出错: {e!s}",
            )
        result.kept_count = kept_count
        result.duplicate_count = duplicate_count
        # 历史失败不能被重新当作创建失败,也不能触发第二次历史写入。
        with preserve_history_result(result):
            self._record_history(root, structure_count, strategy, result)
        return result

    def _record_history(
        self,
        root: str | None,
        structure_count: int | None,
        strategy: ConflictStrategy,
        result: CreateResult,
    ) -> None:
        """记录 mkdir 历史(若注入了 history_store)。形状与原 GUI 内联写入 /
        MkdirController.build_history_record 完全一致(strategy 以 enum 名存储)。
        """
        if self._history_store is None:
            return
        self._history_store.add_record(
            "mkdir",
            {
                "root": str(root) if root is not None else "",
                "structure_count": structure_count if structure_count is not None else 0,
                "strategy": strategy.name,
                "created": result.created_count,
                "skipped": result.skipped_count,
                "success": result.success,
            },
        )
