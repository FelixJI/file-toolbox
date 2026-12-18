"""文档批量整理导出：CLI 与 GUI 共享的计划与执行器。

只复制、不覆盖、不改写来源。每个非待定组只有人工指定的代表进入
``publish/<分类>/<根内相对路径>``（直接沿用 #187 的 relative_path，不套 root_id，root_id 只
进报告）；补充协议组单独进入补充协议分类。多根同路径在预览里标为冲突，要求手调
分类分开或仅选一份，绝不静默覆盖。

执行分三段：先在同步范围外的暂存目录复核整组指纹并复制、读回校验；再逐条检查
目标得到新增 / 同哈希 / 冲突明细；最后以排他重命名提交。只有计划态为新增或同哈希
的项进入执行，预览里的冲突即使执行时目标被删也不会静默变成写入。目标已有同哈希
文件时跳过，内容不同则记为冲突且不覆盖。

已有批次的判定不依赖报告名：``publish/`` 现有集合必须全部属于当前计划（含
Windows 大小写不敏感），且 ``reports/`` 内任一报告的报告头（规则版本、来源根、分类配置）
与每条的来源指纹、选版、命名字段、人工分组、人工复核结论必须与当前计划一致；否则在提交
任何文件前拒绝，要求独立的新批次位置，
不沿用遗漏最新结论的旧报告。同计划重跑只跳过并沿用能完整代表当前结果的已有报告（未取消、
无未处理/失败条目；标注 ``report_reused``，不视为新结果），没有这样的清单才补写；取消后
同计划可补完。扫描失败（来源根不可访问、枚举不全）不是常规排除：``plan_export`` 直接
拒绝，不把不完整批次当成成功交付。报告是精确的 JSONL（不做表格转义，不写正文与
绝对路径；不可编码的文件名字符按 JSON 转义），取消时也落盘已提交清单；CLI 的
``KeyboardInterrupt`` 与协作取消走同一收尾。暂存只删除自己创建的文件并 ``rmdir``，
清理失败可追溯。执行期间持有导出目录级排他锁（固定隐藏 sidecar，不删除），并发导出
要么等锁后被批次检查拒绝，要么超时报错；报告名过长或不可编码在提交前拒绝。
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import stat
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Literal, cast

from file_toolbox.common.store_lock import file_transaction_lock, lock_path_for
from file_toolbox.core.rename_execution import rename_no_replace

from .ai_fields import AcceptedField, accepted_map, check_accepted, validate_accepted_value
from .comparison import Comparison, EvidenceGroup
from .decisions import GroupState, ManualReview, ReviewDecisions, validate_decisions
from .extraction import ExtractionInfo
from .models import (
    RootMap,
    ScanRecord,
    SourceRef,
    normalize_scan_path,
    validate_category,
    validate_root_id,
)
from .review import ReviewBinding, ReviewDocument, ReviewReport
from .rules import _array, _object, _string, _unique_keys
from .scanner import (
    _CHUNK_SIZE,
    ScanCancelled,
    ScanInputChanged,
    _is_link,
    _is_regular,
    _open_readonly,
    check_cancel,
    stream_scan_copy,
    verify_scan_fingerprint,
)

PUBLISH_DIR = "publish"
REPORTS_DIR = "reports"
STAGING_PREFIX = ".ft-staging-"
DEFAULT_REPORT_NAME = "export.jsonl"
EXPORT_SCHEMA_VERSION = 1
_REPORT_NAME_MAX_BYTES = 200
_REPORT_NAME_ATTEMPTS = 1000
# 导出目录级排他锁：固定隐藏 sidecar（store_lock 会在其后加 .lock），不进 publish、不删除。
_EXPORT_LOCK_SIDECAR = ".file-toolbox-export"
_EXPORT_LOCK_TIMEOUT_SECONDS = 10.0
_EXPORT_LOCK_POLL_SECONDS = 0.25
_MAX_ANCESTORS = 512
ChainState = Literal["ok", "missing", "unsafe"]
_PREVIOUS_STATUSES = frozenset({"published", "exists_same"})

ExportStatus = Literal[
    "publish", "published", "exists_same", "conflict", "skip", "unprocessed", "failed"
]
TargetState = Literal["new", "same", "conflict"]


def _key(relative: str) -> str:
    """目标比较键：Windows 文件名大小写不敏感，统一用 normcase。"""
    return os.path.normcase(relative)


def _ref(source: SourceRef) -> str:
    return f"{source.root_id}:{source.relative_path}"


@dataclass(frozen=True)
class Suggestion:
    """可选建议位：仅供人工参考的证据，不参与选择；#192/#193 预留启用入口。"""

    kind: str
    summary: str
    evidence: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExportConfig:
    """显式可见的分类来源：人工设置 > 已确认字段 > 缺省映射。"""

    default_category: str = "未分类"
    supplement_category: str = "补充协议"
    category_field: str | None = None
    manual: Mapping[SourceRef, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        validate_category(self.default_category)
        validate_category(self.supplement_category)
        if self.category_field is not None and (
            not self.category_field or self.category_field != self.category_field.strip()
        ):
            raise ValueError("分类字段名须为无首尾空白的非空名称")
        for name in self.manual.values():
            validate_category(name)


def load_export_config(path: Path) -> ExportConfig:
    """读取显式导出配置；人工分类只引用已扫描来源，不解析任何路径。"""
    with path.open("rb") as stream:
        data = stream.read()
    try:
        raw: object = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError) as error:
        raise ValueError("导出配置须为无重复键的 UTF-8 JSON") from error
    item = _object(
        raw,
        {
            "schema_version",
            "type",
            "default_category",
            "supplement_category",
            "category_field",
            "manual",
        },
        "导出配置",
    )
    if item.get("schema_version") != EXPORT_SCHEMA_VERSION or item.get("type") != (
        "document_export_config"
    ):
        raise ValueError("导出配置类型或版本不受支持")
    optional = {
        name: _string(item, name) if item.get(name) is not None else None
        for name in ("default_category", "supplement_category", "category_field")
    }
    manual: dict[SourceRef, str] = {}
    for entry in _array(item.get("manual", []), "manual"):
        override = _object(entry, {"root_id", "relative_path", "category"}, "人工分类")
        source = SourceRef(_string(override, "root_id"), _string(override, "relative_path"))
        category = _string(override, "category")
        if source in manual and manual[source] != category:
            raise ValueError("同一来源的人工分类重复且不一致")
        manual[source] = category
    values = {name: value for name, value in optional.items() if value is not None}
    return ExportConfig(**values, manual=manual)


@dataclass(frozen=True)
class ExportItem:
    """一条材料的导出来源、选择理由、元数据与目标状态。"""

    source: SourceRef
    status: ExportStatus
    reason_code: str
    reason: str
    group_state: GroupState
    scan: ScanRecord
    selected: bool = False
    category: str | None = None
    target: str | None = None
    target_sha256: str | None = None
    extraction: ExtractionInfo | None = None
    differences: tuple[Comparison, ...] = field(default=(), repr=False)
    manual_review: ManualReview | None = None
    suggestion: Suggestion | None = None
    error: str | None = None
    members: tuple[SourceRef, ...] = ()
    """所属人工分组的全部成员（含未选），供报告对齐。"""
    ai_fields: Mapping[str, AcceptedField] = field(default_factory=dict)
    """已采纳的 AI 字段（按字段名）；与人工值、规则值分开保存。"""

    @property
    def source_sha256(self) -> str | None:
        return self.scan.sha256


@dataclass(frozen=True)
class ExportPlan:
    export_dir: Path
    config: ExportConfig
    binding: ReviewBinding
    items: tuple[ExportItem, ...]
    groups: Mapping[SourceRef, tuple[ScanRecord, ...]]
    """选中项所属组的全部成员扫描记录（含未选成员），执行前一并复核。"""

    def count(self, *statuses: str) -> int:
        return sum(item.status in statuses for item in self.items)

    @property
    def has_selection(self) -> bool:
        """已选但目标无效的材料仍须写入审核报告。"""
        return any(item.selected for item in self.items)

    @property
    def candidates(self) -> tuple[ExportItem, ...]:
        """进入执行的项：计划态为新增或同哈希且目标有效；冲突与未处理项不暂存。"""
        return tuple(
            item
            for item in self.items
            if item.target is not None and item.status in ("publish", "exists_same")
        )

    @property
    def conflicts(self) -> tuple[ExportItem, ...]:
        """预览里的目标冲突项：执行时只复查，绝不升级为写入。"""
        return tuple(
            item for item in self.items if item.target is not None and item.status == "conflict"
        )


@dataclass(frozen=True)
class ExportResult:
    items: tuple[ExportItem, ...]
    report: Path | None
    cancelled: bool
    report_reused: bool
    """True 表示同一批次与已有报告完全一致而沿用旧报告；它不是本次的新结果。"""
    cleanup_errors: tuple[str, ...]
    config: ExportConfig

    def count(self, *statuses: str) -> int:
        return sum(item.status in statuses for item in self.items)

    @property
    def failed(self) -> bool:
        """待定/未选是正常跳过；真冲突与处理失败才让 CLI 非零退出。"""
        return self.count("failed", "unprocessed", "conflict") > 0 or self.cancelled


def _target_relative(
    category: str, source: SourceRef, root: Path, ai: Mapping[str, AcceptedField] = {}
) -> str:
    """目标 = publish/<分类>/<relative_path>；采纳了 AI 的名称/目标目录时改为
    publish/<分类>/<target_dir>/<name>，名称必须保留原扩展名。"""
    validate_category(category)
    validate_root_id(source.root_id)
    relative = root.name if source.relative_path == "." else source.relative_path
    original = PurePosixPath(relative).name
    directory = ai.get("target_dir")
    name = ai.get("name")
    if name is not None:
        validate_accepted_value("name", name.value, source, original)
        leaf = name.value
    else:
        leaf = original
    if directory is not None:
        validate_accepted_value("target_dir", directory.value, source)
        parts = [PUBLISH_DIR, category, *directory.value.split("/"), leaf]
    else:
        parts = [PUBLISH_DIR, category, *relative.split("/")[:-1], leaf]
    if any("\\" in part or ":" in part or any(ord(char) < 32 for char in part) for part in parts):
        raise ValueError("目标路径含不允许的字符")
    if os.name == "nt" and any(
        Path(part).name != part or os.path.isreserved(part) for part in parts
    ):
        raise ValueError("目标路径含 Windows 保留名称或路径字符")
    return "/".join(parts)


def _target_path(export_dir: Path, target: str) -> Path:
    return export_dir.joinpath(*target.split("/"))


def _nearest_existing(path: Path) -> Path:
    """最近存在的祖先；向上遍历在文件系统根终止并有深度上限（NAS 断开时不悬挂）。"""
    current = path
    for _ in range(_MAX_ANCESTORS):
        if os.path.lexists(current):
            return current
        if current.parent == current:
            break
        current = current.parent
    else:
        raise ValueError("路径层级过深，无法确认物理位置")
    try:
        current.resolve(strict=True)
    except OSError as error:
        raise ValueError(f"路径的根 {current.anchor or current} 当前不可访问") from error
    return current


def _physical(path: Path) -> Path:
    """解析最近存在的祖先（含 junction/链接）再拼回尚不存在的各级，供交叉比较。"""
    missing: list[str] = []
    current = path
    for _ in range(_MAX_ANCESTORS):
        if os.path.lexists(current):
            break
        if current.parent == current:
            raise ValueError(f"路径的根 {current.anchor or current} 当前不可访问")
        missing.append(current.name)
        current = current.parent
    else:
        raise ValueError("路径层级过深，无法确认物理位置")
    try:
        return current.resolve(strict=True).joinpath(*reversed(missing))
    except OSError as error:
        raise ValueError("无法确认导出目录或来源根的物理位置") from error


def _verify_real_dir(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or _is_link(info):
        raise OSError(errno.EEXIST, "路径经过链接、重解析点或非目录项")


def check_export_location(roots: RootMap, export_dir: Path) -> Path:
    """导出目录须在所有来源根之外：按用户路径和物理路径双向比较，含尚不存在的多级。"""
    export_dir = normalize_scan_path(export_dir)
    physical_export = _physical(export_dir)
    for root in roots.paths.values():
        physical_root = _physical(root)
        if any(
            candidate.is_relative_to(reference) or reference.is_relative_to(candidate)
            for candidate in (export_dir, physical_export)
            for reference in (root, physical_root)
        ):
            raise ValueError("导出目录与来源根交叉；请选择同步范围之外的独立目录")
    # 既检查输入路径也检查解析后的路径，防止经目录别名写入已有批次。
    for candidate in {export_dir, physical_export}:
        for directory in (candidate, *candidate.parents):
            if os.path.normcase(directory.name) not in (PUBLISH_DIR, REPORTS_DIR):
                continue
            if os.path.lexists(lock_path_for(directory.parent / _EXPORT_LOCK_SIDECAR)):
                raise ValueError("导出目录位于已有批次的发布或报告目录内，请选择独立目录")
    for path in (export_dir, export_dir / PUBLISH_DIR, export_dir / REPORTS_DIR):
        if os.path.lexists(path):
            _verify_real_dir(path)
    return export_dir


def _chain_state(base: Path, directory: Path) -> ChainState:
    """只读检查 base 到 directory 的每一级；链接或非目录即不安全，不再往下读。"""
    current = base
    for part in (".", *directory.relative_to(base).parts):
        if part != ".":
            current = current / part
        if not os.path.lexists(current):
            return "missing"
        info = current.lstat()
        if not stat.S_ISDIR(info.st_mode) or _is_link(info):
            return "unsafe"
    return "ok"


def _ensure_real_dir_chain(
    base: Path, directory: Path, cancel_check: Callable[[], bool] | None
) -> None:
    """从已验证的 base 逐级创建并复核到 directory；任一级是链接或非目录即拒绝。"""
    _verify_real_dir(base)
    current = base
    for part in directory.relative_to(base).parts:
        current = current / part
        with contextlib.suppress(FileExistsError):
            current.mkdir(exist_ok=True)
        check_cancel(cancel_check)
        _verify_real_dir(current)


def _hash_file(path: Path, cancel_check: Callable[[], bool] | None) -> str:
    digest = hashlib.sha256()
    with open(path, "rb", buffering=0, opener=_open_readonly) as stream:
        while True:
            check_cancel(cancel_check)
            block = stream.read(_CHUNK_SIZE)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _inspect_target(
    path: Path, expected: str, cancel_check: Callable[[], bool] | None
) -> tuple[TargetState, str | None]:
    """调用方已确认父级链是真实目录；目标存在时比较 SHA-256，链接或目录视为冲突。"""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "new", None
    if not _is_regular(info):
        return "conflict", None
    try:
        actual = _hash_file(path, cancel_check)
    except OSError:
        return "conflict", None
    return ("same", actual) if actual == expected else ("conflict", actual)


_TARGET_DETAIL = {
    "new": "复制为新文件",
    "same": "目标已存在且 SHA-256 相同，跳过",
    "conflict": "目标已存在但内容不同，不覆盖",
}
_PLAN_STATUS: Mapping[TargetState, ExportStatus] = {
    "new": "publish",
    "same": "exists_same",
    "conflict": "conflict",
}
_SAME_STATUS: Mapping[TargetState, ExportStatus] = {
    "same": "exists_same",
    "new": "unprocessed",
    "conflict": "conflict",
}


def _inspect_item(
    export_dir: Path, item: ExportItem, cancel_check: Callable[[], bool] | None
) -> tuple[TargetState, str | None, str]:
    """publish 内部经过链接时不读取其指向的外部文件，直接按冲突处理。"""
    assert item.target is not None and item.scan.sha256 is not None
    target = _target_path(export_dir, item.target)
    chain = _chain_state(export_dir / PUBLISH_DIR, target.parent)
    if chain == "missing":
        return "new", None, _TARGET_DETAIL["new"]
    if chain == "unsafe":
        return "conflict", None, "目标路径经过链接或重解析点，不读取、不覆盖"
    state, digest = _inspect_target(target, item.scan.sha256, cancel_check)
    return state, digest, _TARGET_DETAIL[state]


def _suggestion(doc: ReviewDocument, group: EvidenceGroup | None) -> Suggestion | None:
    """只承载确定性的候选证据，不产生任何自动选择。"""
    if doc.supplement_hint:
        return Suggestion("supplement_hint", "文件名提示可能为补充协议，仅供人工参考", ("文件名",))
    if group is not None:
        return Suggestion(
            "candidate_group",
            f"候选同组（{group.kind}，共 {len(group.members)} 个成员），仅供人工参考",
            tuple(f"{member.root_id}:{member.relative_path}" for member in group.members),
        )
    return None


def _category(
    doc: ReviewDocument,
    group_state: GroupState,
    config: ExportConfig,
    ai: Mapping[str, AcceptedField],
) -> tuple[str | None, str, str]:
    """返回 (分类, 理由码, 说明)；人工设置 > 已采纳的 AI 分类 > 已确认字段 > 缺省映射。
    字段冲突或缺省均显式可见；AI 分类不会覆盖人工值。"""
    if doc.scan.source in config.manual:
        return config.manual[doc.scan.source], "manual_category", "人工设置的分类"
    adopted = ai.get("category")
    if adopted is not None:
        try:
            validate_category(adopted.value)
        except ValueError:
            return None, "ai_category_invalid", "采纳的 AI 分类不是有效分类名"
        return adopted.value, "ai_category", f"采纳的 AI 建议分类（模型 {adopted.model or '未知'}）"
    named = doc.scan.fields.get(config.category_field) if config.category_field else None
    if named is not None and not named.conflict:
        try:
            validate_category(named.selected.value)
        except ValueError:
            return None, "category_invalid", f"分类字段 {config.category_field} 的值不是有效分类名"
        return named.selected.value, "field_category", f"来自已确认字段 {config.category_field}"
    default = config.supplement_category if group_state == "supplement" else config.default_category
    if named is not None:
        return (
            default,
            "category_conflict",
            f"分类字段 {config.category_field} 存在冲突，使用缺省分类 {default}",
        )
    return default, "default_category", f"使用缺省分类 {default}"


def _check_scan_complete(report: ReviewReport) -> None:
    """扫描失败（来源根不可访问、子目录无法完整枚举）不是常规排除：缺的材料进不了计划，
    按 ``scan_summary.failed`` 拦下并指出来源与原因，不把不完整批次当成成功交付。"""
    failed = report.scan_summary.failed
    if not failed:
        return
    shown = "；".join(
        f"{_ref(record.source)} {record.issue.code}：{record.issue.message}"
        if record.issue is not None
        else f"{_ref(record.source)}：{record.status}"
        for record in report.scan_issues[:3]
    )
    raise ValueError(
        f"来源扫描失败 {failed} 处，材料可能不完整，不能按完整批次导出：{shown}"
        + ("…" if failed > 3 else "")
        + "；请修复来源后重新扫描审阅"
    )


def plan_export(
    roots: RootMap,
    report: ReviewReport,
    decisions: ReviewDecisions,
    config: ExportConfig,
    export_dir: Path,
    *,
    cancel_check: Callable[[], bool] | None = None,
) -> ExportPlan:
    """只读计划：复核决定绑定、拦下扫描失败、解析分类并检查目标是否已存在；不写任何文件。"""
    validate_decisions(report, decisions)
    _check_scan_complete(report)
    check_accepted(report, decisions.ai_fields, roots=roots)
    export_dir = check_export_location(roots, export_dir)
    docs = {doc.scan.source: doc for doc in report.documents}
    if any(source not in docs for source in config.manual):
        raise ValueError("人工分类引用了当前扫描中不存在的来源")
    group_of = {source: group for group in decisions.groups for source in group.members}
    reviews = {review.source: review for review in decisions.manual_reviews}
    differences: dict[SourceRef, list[Comparison]] = {}
    for comparison in report.comparisons:
        differences.setdefault(comparison.before, []).append(comparison)
        differences.setdefault(comparison.after, []).append(comparison)
    evidence: dict[SourceRef, EvidenceGroup] = {}
    for evidence_group in report.groups:
        for member in evidence_group.members:
            evidence.setdefault(member, evidence_group)
    groups: dict[SourceRef, tuple[ScanRecord, ...]] = {}
    finalized: dict[SourceRef, ExportItem] = {}
    targeted: list[tuple[ExportItem, str]] = []
    for doc in report.documents:
        check_cancel(cancel_check)
        source = doc.scan.source
        group = group_of[source]
        selected = group.state == "supplement" or (
            group.state == "reviewed" and group.representative == source
        )
        base = ExportItem(
            source=source,
            status="skip",
            reason_code="",
            reason="",
            group_state=group.state,
            scan=doc.scan,
            selected=selected,
            extraction=doc.extraction,
            differences=tuple(differences.get(source, ())),
            manual_review=reviews.get(source),
            suggestion=_suggestion(doc, evidence.get(source)),
            members=tuple(group.members),
            ai_fields=accepted_map(decisions.ai_fields, source),
        )
        if not selected:
            if group.state == "pending":
                code, text = "pending_group", "所在组仍待定，未导出"
            elif group.representative is None:
                code, text = "no_representative", "已审阅但未指定代表，未导出"
            else:
                code, text = "not_representative", "同组中未选为代表，未导出"
            finalized[source] = replace(base, reason_code=code, reason=text)
            continue
        groups[source] = tuple(
            docs[member].scan for member in group.members if docs[member].scan.sha256 is not None
        )
        if doc.scan.status != "ok" or doc.scan.sha256 is None:
            finalized[source] = replace(
                base,
                status="unprocessed",
                reason_code="no_fingerprint",
                reason="无可核验的扫描指纹，未导出",
            )
            continue
        category, code, note = _category(doc, group.state, config, base.ai_fields)
        if category is None:
            finalized[source] = replace(base, status="unprocessed", reason_code=code, reason=note)
            continue
        try:
            target = _target_relative(category, source, roots.paths[source.root_id], base.ai_fields)
        except ValueError as error:
            finalized[source] = replace(
                base, status="unprocessed", reason_code="path_invalid", reason=str(error)
            )
            continue
        targeted.append((replace(base, category=category, reason_code=code, reason=note), target))
    collisions = Counter(_key(target) for _, target in targeted)
    # 同一批次不能同时把一个路径当成文件和父目录。按路径组件匹配，避免误判同名前缀。
    blocked = {key for key, count in collisions.items() if count > 1}
    for key in collisions:
        check_cancel(cancel_check)
        for parent in Path(key).parents:
            if str(parent) in collisions:
                blocked.update((key, str(parent)))
    for candidate, target in targeted:
        check_cancel(cancel_check)
        source = candidate.source
        if _key(target) in blocked:
            finalized[source] = replace(
                candidate,
                status="conflict",
                target=target,
                reason_code="target_collision",
                reason=f"{candidate.reason}；目标重名或文件与目录冲突，请调整分类或仅选一份",
            )
            continue
        state, target_hash, detail = _inspect_item(
            export_dir, replace(candidate, target=target), cancel_check
        )
        status = _PLAN_STATUS[state]
        finalized[source] = replace(
            candidate,
            status=status,
            target=target,
            target_sha256=target_hash,
            reason=f"{candidate.reason}；{detail}",
        )
    items = tuple(finalized[doc.scan.source] for doc in report.documents)
    return ExportPlan(export_dir, config, report.binding, items, groups)


def validate_report_name(name: str) -> str:
    """报告名是 reports/ 内的单个 .jsonl 文件名；同名已存在时改用带时间戳的备用名，
    不覆盖。长度按 UTF-8 字节限制且必须可编码：超长或不可编码的名字在副本提交后
    才落盘失败会丢清单，必须在执行前拒绝。"""
    try:
        size = len(name.encode("utf-8"))
    except UnicodeEncodeError:
        raise ValueError("报告名含不可编码的字符") from None
    if size > _REPORT_NAME_MAX_BYTES:
        raise ValueError(f"报告名过长（UTF-8 编码不能超过 {_REPORT_NAME_MAX_BYTES} 字节）")
    if (
        not name
        or name != name.strip()
        or name != Path(name).name
        or not name.endswith(".jsonl")
        or name.startswith(".")
        or not name.isprintable()
    ):
        raise ValueError("报告名须为 reports 目录内的 .jsonl 文件名")
    if os.name == "nt" and os.path.isreserved(name):
        raise ValueError("报告名不能是 Windows 保留名称")
    return name


# ------------------------------------------------------------------ 报告
def _entry(item: ExportItem) -> dict[str, object]:
    """单条结果：来源（root_id 进报告）、目标、两端 SHA-256、选择理由、来源字段与人工
    元数据；文本按原值精确写入，不含正文与绝对路径。"""
    scan = item.scan
    review = item.manual_review
    extraction = item.extraction
    return {
        "type": "export_entry",
        "source": {"root_id": item.source.root_id, "relative_path": item.source.relative_path},
        "status": item.status,
        "selected": item.selected,
        "group_state": item.group_state,
        "group_members": [_ref(member) for member in item.members],
        "reason_code": item.reason_code,
        "reason": item.reason,
        "category": item.category,
        "target": item.target,
        "source_sha256": item.source_sha256,
        "target_sha256": item.target_sha256,
        "scan": {
            "status": scan.status,
            "format": scan.format,
            "size": scan.size,
            "mtime_ns": scan.mtime_ns,
            "issue": scan.issue.message if scan.issue is not None else None,
        },
        "fields": {
            name: {
                "value": record.selected.value,
                "source": record.selected.source,
                "conflict": record.conflict,
            }
            for name, record in scan.fields.items()
        },
        "manual_review": None
        if review is None
        else {
            "signature": review.signature,
            "approval": review.approval,
            "validity": review.validity,
        },
        "suggestion": item.suggestion.kind if item.suggestion is not None else None,
        "ai_fields": {name: field.report_json() for name, field in sorted(item.ai_fields.items())},
        "differences": [
            {
                "kind": comparison.kind,
                "other": _ref(
                    comparison.after if comparison.before == item.source else comparison.before
                ),
                "similarity": comparison.similarity,
                "fragments": len(comparison.fragments),
            }
            for comparison in item.differences
        ],
        "extraction": None
        if extraction is None
        else {
            "status": extraction.status,
            "coverage": extraction.coverage,
            "blocks": extraction.blocks,
        },
        "error": item.error,
    }


@dataclass(frozen=True)
class _Previous:
    target: str | None
    source_sha256: str | None
    status: str
    reason_code: str
    review: tuple[str, str, str] | None = None
    """旧报告的人工复核结论（签章、审批、有效性）；无人工复核为 None。"""
    group_state: str = ""
    selected: bool = False
    members: tuple[SourceRef, ...] = ()
    category: str | None = None
    fields: tuple[tuple[str, str, str, bool], ...] = ()
    """旧报告里的分类与命名字段（名、值、来源、是否冲突，按名排序）：命名规则或人工字段
    变化时旧报告不再代表当前结果。"""
    ai_fields: tuple[tuple[str, str, str, bool], ...] = ()
    """旧报告里已采纳的 AI 字段（字段名、值、来源模型、是否编辑过）；旧版报告无此键为空。"""

    @property
    def identity(self) -> tuple[object, ...]:
        """跨报告一致性比较键；分组成员按无序集合比较。"""
        return (
            self.target,
            self.source_sha256,
            self.review,
            self.group_state,
            self.selected,
            frozenset(self.members),
            self.category,
            self.fields,
            self.ai_fields,
        )


def _member(text: object) -> SourceRef:
    if not isinstance(text, str):
        raise ValueError("报告条目的分组成员无效")
    root_id, separator, relative = text.partition(":")
    if not separator or not root_id or not relative:
        raise ValueError("报告条目的分组成员无效")
    return SourceRef(root_id, relative)


def _flag(record: Mapping[str, object]) -> bool:
    flag = record.get("conflict")
    if not isinstance(flag, bool):
        raise ValueError("报告条目的命名字段或分类无效")
    return flag


def _comparable_entry(row: dict[str, object]) -> dict[str, object]:
    """首次提交和同内容重跑的操作不同，交付结果相同。其余字段（含冲突目标指纹）须一致。"""
    if row["status"] in _COMMITTED:
        row["status"] = "exists_same"
        row.pop("reason_code", None)
        row.pop("reason", None)
    members = row.get("group_members")
    if isinstance(members, list):
        row["group_members"] = sorted(members)
    return row


def _load_reports(paths: Sequence[Path]) -> tuple[dict[SourceRef, _Previous], list[_Loaded]]:
    """合并 reports/ 内全部报告（已提交条目优先于未处理条目）并逐份保留取消标记：读不出来
    就拒绝，不把陈旧或损坏的报告当作新结果。人工分组与复核结论一并读出供批次核对。"""
    previous: dict[SourceRef, _Previous] = {}
    loaded: list[_Loaded] = []

    def accept(source: SourceRef, entry: _Previous) -> None:
        known = previous.get(source)
        if known is None or (known.status == "unprocessed" and entry.status != "unprocessed"):
            previous[source] = entry
            return
        if known.identity != entry.identity:
            raise ValueError("已有导出报告彼此不一致，无法核对选版")

    try:
        for path in paths:
            with path.open("r", encoding="utf-8") as stream:
                raw: list[object] = [json.loads(line) for line in stream]
            if not raw or not isinstance(raw[0], dict) or raw[0].get("type") != "export_header":
                raise ValueError("缺少导出报告头")
            first = raw[0]
            if first.get("schema_version") != EXPORT_SCHEMA_VERSION or not isinstance(
                first.get("report_name"), str
            ):
                raise ValueError("导出报告头版本或字段无效")
            header = _Header.parse(first)
            parsed: list[tuple[SourceRef, _Previous]] = []
            entries: dict[SourceRef, dict[str, object]] = {}
            for row in raw[1:-1]:
                if not isinstance(row, dict) or row.get("type") != "export_entry":
                    raise ValueError("报告条目类型无效")
                source, target = row["source"], row["target"]
                if not isinstance(source, dict) or not (target is None or isinstance(target, str)):
                    raise ValueError("报告条目缺少来源或目标")
                status, sha = row["status"], row["source_sha256"]
                code = row["reason_code"]
                if (
                    not isinstance(status, str)
                    or not isinstance(code, str)
                    or not (sha is None or isinstance(sha, str))
                ):
                    raise ValueError("报告条目状态无效")
                review, state, selected = (
                    row.get("manual_review"),
                    row.get("group_state"),
                    row.get("selected"),
                )
                if (
                    (review is not None and not isinstance(review, dict))
                    or not isinstance(state, str)
                    or not isinstance(selected, bool)
                ):
                    raise ValueError("报告条目的人工复核或分组无效")
                raw_fields, category = row.get("fields", {}), row.get("category")
                if not isinstance(raw_fields, dict) or not (
                    category is None or isinstance(category, str)
                ):
                    raise ValueError("报告条目的命名字段或分类无效")
                fields = []
                for name, record in raw_fields.items():
                    if not isinstance(record, dict):
                        raise ValueError("报告条目的命名字段或分类无效")
                    fields.append(
                        (name, _string(record, "value"), _string(record, "source"), _flag(record))
                    )
                raw_ai, ai_fields = row.get("ai_fields", {}), []
                if not isinstance(raw_ai, dict):
                    raise ValueError("报告条目的 AI 字段无效")
                for name, record in raw_ai.items():
                    if not isinstance(record, dict) or not isinstance(record.get("edited"), bool):
                        raise ValueError("报告条目的 AI 字段无效")
                    evidence, model = record.get("evidence_ids", []), record.get("model")
                    if (
                        not isinstance(evidence, list)
                        or not all(isinstance(item, str) for item in evidence)
                        or not isinstance(model, str)
                    ):
                        raise ValueError("报告条目的 AI 字段无效")
                    ai_fields.append((name, _string(record, "value"), model, record["edited"]))
                ref = SourceRef(str(source["root_id"]), str(source["relative_path"]))
                if ref in entries:
                    raise ValueError("报告中有重复来源")
                parsed.append(
                    (
                        ref,
                        _Previous(
                            target,
                            sha,
                            status,
                            code,
                            None
                            if review is None
                            else (
                                _string(review, "signature"),
                                _string(review, "approval"),
                                _string(review, "validity"),
                            ),
                            state,
                            selected,
                            tuple(
                                _member(member)
                                for member in _array(row.get("group_members", []), "group_members")
                            ),
                            category,
                            tuple(sorted(fields)),
                            tuple(sorted(ai_fields)),
                        ),
                    )
                )
                entries[ref] = _comparable_entry(row)
            summary = raw[-1]
            # 截断的报告（只剩头、缺 summary 或数目不符）不能当成“没有报告”或完整报告。
            if (
                not parsed
                or not isinstance(summary, dict)
                or summary.get("type") != "export_summary"
                or not isinstance(summary.get("cancelled"), bool)
            ):
                raise ValueError("导出报告缺少条目或结尾汇总")
            # 汇总键 skipped 对应条目状态 skip。
            if summary.get("total") != len(parsed) or any(
                summary.get(key) != sum(entry.status == status for _, entry in parsed)
                for key, status in (
                    ("published", "published"),
                    ("exists_same", "exists_same"),
                    ("conflict", "conflict"),
                    ("skipped", "skip"),
                    ("unprocessed", "unprocessed"),
                    ("failed", "failed"),
                )
            ):
                raise ValueError("导出报告汇总与条目数目不符（可能已截断）")
            # 报告头是批次的一部分：规则版本、来源根与分类配置跟其他报告或条目对不上就不能核对。
            if loaded and loaded[-1].header != header:
                raise ValueError(
                    "已有导出报告彼此不一致（规则版本、来源根或分类配置不同），无法核对"
                )
            if not {source.root_id for source, _ in parsed} <= set(header.root_ids):
                raise ValueError("导出报告头的来源根与条目不符")
            for source, entry in parsed:
                accept(source, entry)
            loaded.append(_Loaded(path, cast("bool", summary["cancelled"]), entries, header))
    except (StopIteration, OSError, ValueError, KeyError, TypeError) as error:
        if str(error).startswith("已有导出报告彼此不一致"):
            raise
        raise ValueError(
            f"已有导出报告无法核对（空文件、损坏、截断或版本不符：{type(error).__name__}）；"
            "请移走旧报告或使用独立的新批次目录"
        ) from error
    return previous, loaded


@dataclass(frozen=True)
class _Loaded:
    """一份已有报告：取消标记、全部条目与报告头，供挑选能完整代表当前结果的清单。"""

    path: Path
    cancelled: bool
    entries: dict[SourceRef, dict[str, object]]
    header: _Header


@dataclass(frozen=True)
class _Header:
    """报告头里绑定规则与来源的字段：规则版本、来源根顺序与分类配置（含人工分类）。
    任一与当前不同，旧报告就不是当前依据，不能沿用。"""

    rule_version: str
    root_ids: tuple[str, ...]
    default_category: str | None
    supplement_category: str | None
    category_field: str | None
    manual_categories: tuple[tuple[str, str, str], ...]

    @classmethod
    def parse(cls, header: Mapping[str, object]) -> _Header:
        """逐字段校验类型；可选字段为 null 表示未设置。"""
        texts: dict[str, str | None] = {
            name: value
            for name in (
                "rule_version",
                "default_category",
                "supplement_category",
                "category_field",
            )
            if (value := header.get(name)) is None or isinstance(value, str)
        }
        rule_version = texts.get("rule_version")
        if len(texts) < 4 or rule_version is None:
            raise ValueError("导出报告头版本或字段无效")
        manual = []
        for entry in _array(header.get("manual_categories", []), "manual_categories"):
            item = _object(entry, {"root_id", "relative_path", "category"}, "人工分类")
            manual.append(
                (
                    _string(item, "root_id"),
                    _string(item, "relative_path"),
                    _string(item, "category"),
                )
            )
        roots = tuple(
            _string({"root_id": root}, "root_id")
            for root in _array(header.get("root_ids"), "root_ids")
        )
        return cls(
            rule_version,
            roots,
            texts["default_category"],
            texts["supplement_category"],
            texts["category_field"],
            tuple(sorted(manual)),
        )

    @classmethod
    def current(cls, plan: ExportPlan, config: ExportConfig) -> _Header:
        return cls(
            plan.binding.rule_version,
            tuple(plan.binding.root_ids),
            config.default_category,
            config.supplement_category,
            config.category_field,
            tuple(
                sorted(
                    (source.root_id, source.relative_path, category)
                    for source, category in config.manual.items()
                )
            ),
        )

    def changes(self, now: _Header) -> list[str]:
        """与当前头部不同的项的中文名，供拒绝信息使用。"""
        labels = {
            "rule_version": "规则版本",
            "root_ids": "来源根",
            "default_category": "缺省分类",
            "supplement_category": "补充协议分类",
            "category_field": "分类字段",
            "manual_categories": "人工分类",
        }
        return [
            label for name, label in labels.items() if getattr(self, name) != getattr(now, name)
        ]


def _check_headers(loaded: Sequence[_Loaded], plan: ExportPlan, config: ExportConfig) -> None:
    """旧报告头的规则版本、来源根与分类配置须与当前一致：否则沿用会把与当前规则/配置矛盾的
    报告当成同一批次，要求独立的新批次目录。"""
    now = _Header.current(plan, config)
    for report in loaded:
        changed = report.header.changes(now)
        if changed:
            raise ValueError(
                f"已有导出报告的{'、'.join(changed)}与当前不同；"
                "沿用会与当前规则或配置矛盾，请使用独立的新批次目录"
            )


def _complete_report(
    loaded: Sequence[_Loaded],
    items: Sequence[ExportItem],
    preferred: Path,
    header: _Header,
) -> Path | None:
    """能完整代表当前结果的已有报告：未取消、报告头一致、来源集合一致且每个来源的状态
    与当前相符（已提交条目在本次重跑为同哈希跳过）；请求的文件名优先，没有则返回 None。"""
    current = {item.source: _comparable_entry(_entry(item)) for item in items}
    ordered = [report for report in loaded if report.path == preferred]
    ordered += [report for report in loaded if report.path != preferred]
    for report in ordered:
        if not report.cancelled and report.header == header and report.entries == current:
            return report.path
    return None


_COMMITTED = frozenset({"published", "exists_same"})


def _same_target(item: ExportItem, entry: _Previous | None) -> bool:
    """同目标且同来源指纹：只有这种补提交（上次取消、失败或已发布副本被删）不会混入新版本。"""
    return (
        entry is not None
        and item.target is not None
        and item.target == entry.target
        and entry.source_sha256 is not None
        and item.source_sha256 == entry.source_sha256
    )


def _describe_review(review: tuple[str, str, str] | None) -> str:
    if review is None:
        return "无人工复核"
    return "、".join(
        f"{name}={value}"
        for name, value in zip(("signature", "approval", "validity"), review, strict=True)
    )


def _changed_fields(entry: _Previous, item: ExportItem) -> list[str]:
    """旧报告与当前计划不同的命名字段名（值、来源规则或冲突标记任一不同）及分类；
    只列字段名，不回显字段值。"""
    old = {name: (value, origin, conflict) for name, value, origin, conflict in entry.fields}
    now = {
        name: (record.selected.value, record.selected.source, record.conflict)
        for name, record in item.scan.fields.items()
    }
    changed = [name for name in sorted(set(old) | set(now)) if old.get(name) != now.get(name)]
    if entry.category != item.category:
        changed.append("分类")
    old_ai = {name: (value, model, edited) for name, value, model, edited in entry.ai_fields}
    now_ai = {
        name: (field.value, field.model, field.edited) for name, field in item.ai_fields.items()
    }
    changed.extend(
        f"AI {name}"
        for name in sorted(set(old_ai) | set(now_ai))
        if old_ai.get(name) != now_ai.get(name)
    )
    return changed


def _check_metadata(source: SourceRef, entry: _Previous, item: ExportItem) -> None:
    """人工分组、复核结论、分类与命名字段是报告的一部分（含待定、补充协议与未选成员）：
    与旧报告不同时沿用会遗漏最新结论，要求独立的新批次。"""
    review = item.manual_review
    now = (review.signature, review.approval, review.validity) if review is not None else None
    if entry.review != now:
        raise ValueError(
            f"人工复核结论已变化：旧报告中 {_ref(source)} 为{_describe_review(entry.review)}，"
            f"当前为{_describe_review(now)}；请使用独立的新批次目录"
        )
    if (entry.group_state, entry.selected, frozenset(entry.members)) != (
        item.group_state,
        item.selected,
        frozenset(item.members),
    ):
        raise ValueError(
            f"人工分组已变化：旧报告中 {_ref(source)} 为 {entry.group_state}"
            f"（{'已选' if entry.selected else '未选'}，{len(entry.members)} 个成员），"
            f"当前为 {item.group_state}（{'已选' if item.selected else '未选'}，"
            f"{len(item.members)} 个成员）；请使用独立的新批次目录"
        )
    changed = _changed_fields(entry, item)
    if changed:
        # 命名规则/人工字段变了：文件与目标可能不变，但旧报告的字段已不是当前依据。
        raise ValueError(
            f"命名字段或分类已变化：{_ref(source)} 的 {'、'.join(changed)}；"
            "命名规则或人工字段已不是旧报告的依据，请使用独立的新批次目录"
        )


def _check_previous_batch(previous: Mapping[SourceRef, _Previous], plan: ExportPlan) -> None:
    """旧报告只有在其来源集合、每个条目的指纹、人工分组与复核结论都与当前计划一致时
    才能沿用；已提交或未处理的来源还必须仍被当前计划以同一目标选中。"""
    current = {item.source: item for item in plan.items}
    added = sorted(set(current) - set(previous))
    removed = sorted(set(previous) - set(current))
    if added or removed:
        shown = "、".join([*(_ref(s) for s in added[:3]), *(_ref(s) for s in removed[:3])])
        raise ValueError(
            f"来源集合已变化：当前计划新增 {len(added)} 个、缺少 {len(removed)} 个来源（{shown}），"
            "旧报告条目数不同；请使用独立的新批次目录"
        )
    for source, entry in previous.items():
        item = current[source]
        if (entry.status in _COMMITTED or entry.status == "unprocessed") and (
            not item.selected or item.target != entry.target
        ):
            now = "未选中" if not item.selected else f"目标为 {item.target}"
            raise ValueError(
                f"选版或分类已变化：旧报告把 {_ref(source)} 导出到 {entry.target}，当前计划{now}；"
                "继续写入会让 publish 混入旧版本，请使用独立的新批次目录"
            )
        # 待定/未选项只在报告里出现：指纹变化同样说明旧报告不再代表当前扫描。
        if entry.source_sha256 != item.source_sha256:
            raise ValueError(
                f"来源 {_ref(source)} 的指纹与旧报告不同，人工决定依据失效；"
                "请重新审阅，并使用独立的新批次目录"
            )
        _check_metadata(source, entry, item)


def _check_rerun(previous: Mapping[SourceRef, _Previous], outcomes: Sequence[ExportItem]) -> None:
    """已有报告时只允许：同哈希跳过、与旧报告完全相同的冲突，或对同目标同指纹条目的
    补提交（上次取消、失败、或已发布副本被删）。任何新增或新冲突都在提交前拒绝。"""
    added: list[str] = []
    conflicts: list[str] = []
    for item in outcomes:
        entry = previous.get(item.source)
        same = _same_target(item, entry)
        if item.status == "exists_same":
            continue
        if item.status == "conflict":
            if (
                same
                and entry is not None
                and entry.status == "conflict"
                and entry.reason_code == item.reason_code
            ):
                continue  # 旧报告里同样的冲突：没有变化，仍然不写入
            conflicts.append(item.source.relative_path)
        elif item.status in ("publish", "unprocessed") and same:
            continue  # 补提交，或同哈希目标在预览后被删：不写入，重新预览即可
        else:
            added.append(item.source.relative_path)
    if added or conflicts:
        shown = "、".join([*added[:3], *conflicts[:3]])
        raise ValueError(
            f"已有批次报告，本批次含 {len(added)} 个新增、{len(conflicts)} 个冲突项（{shown}）；"
            "更新请在独立的新批次目录完成。查看变化：对比 reports/ 内旧报告与本次预览（不带 --yes）"
        )


def _report_rows(result: ExportResult, plan: ExportPlan, report_name: str) -> Iterator[str]:
    config = result.config
    header: dict[str, object] = {
        "type": "export_header",
        "schema_version": EXPORT_SCHEMA_VERSION,
        "report_name": report_name,
        "rule_version": plan.binding.rule_version,
        "root_ids": list(plan.binding.root_ids),
        "default_category": config.default_category,
        "supplement_category": config.supplement_category,
        "category_field": config.category_field,
        "manual_categories": [
            {"root_id": source.root_id, "relative_path": source.relative_path, "category": category}
            for source, category in sorted(config.manual.items())
        ],
    }
    yield json.dumps(header, ensure_ascii=False)
    for item in result.items:
        yield json.dumps(_entry(item), ensure_ascii=False)
    yield json.dumps(
        {
            "type": "export_summary",
            "total": len(result.items),
            "published": result.count("published"),
            "exists_same": result.count("exists_same"),
            "conflict": result.count("conflict"),
            "skipped": result.count("skip"),
            "unprocessed": result.count("unprocessed"),
            "failed": result.count("failed"),
            "cancelled": result.cancelled,
        },
        ensure_ascii=False,
    )


# ------------------------------------------------------------ 已有批次判定
def _walk_publish(publish_dir: Path, cancel_check: Callable[[], bool] | None) -> dict[str, Path]:
    """publish/ 现有文件集合（normcase 键 → 路径）；链接、重解析点与非普通文件一律拒绝。"""
    existing: dict[str, Path] = {}
    if not os.path.lexists(publish_dir):
        return existing
    _verify_real_dir(publish_dir)
    pending = [publish_dir]
    while pending:
        directory = pending.pop()
        check_cancel(cancel_check)
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    if _is_link(info) or not (stat.S_ISDIR(info.st_mode) or _is_regular(info)):
                        raise ValueError(
                            "publish 内含链接、重解析点或非常规文件；请先移走或使用独立的新批次目录"
                        )
                    path = Path(entry.path)
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(path)
                        continue
                    # 键与计划目标同形：publish/<分类>/<相对路径>，按 normcase 比较。
                    relative = f"{PUBLISH_DIR}/{path.relative_to(publish_dir).as_posix()}"
                    existing[_key(relative)] = path
        except OSError as error:
            raise ValueError(f"无法读取 publish 现有文件（{_describe(error)}）") from error
    return existing


def _list_reports(reports_dir: Path) -> list[Path]:
    if not os.path.lexists(reports_dir):
        return []
    _verify_real_dir(reports_dir)
    reports: list[Path] = []
    with os.scandir(reports_dir) as entries:
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            if _is_link(info) or not _is_regular(info):
                raise ValueError("reports 内含链接或非常规文件；请先移走再导出")
            if entry.name.endswith(".jsonl"):
                reports.append(Path(entry.path))
    return sorted(reports)


def _check_existing_batch(existing: Mapping[str, Path], plan: ExportPlan) -> None:
    """publish/ 里只能有当前计划声明的目标；未声明的额外文件意味着批次不同。"""
    declared = {_key(item.target) for item in plan.items if item.target is not None}
    extra = sorted(set(existing) - declared)
    if extra:
        shown = "、".join(extra[:3])
        raise ValueError(
            f"publish 含 {len(extra)} 个不在当前计划中的文件（{shown}）；请使用独立的新批次目录"
        )


# ------------------------------------------------------------------ 执行
def _describe(error: BaseException) -> str:
    """只保留异常类别与系统说明，不把绝对路径写进报告。"""
    detail = getattr(error, "strerror", None)
    return f"{type(error).__name__}: {detail}" if detail else type(error).__name__


def _failed(item: ExportItem, code: str, text: str) -> ExportItem:
    return replace(item, status="failed", reason_code=code, reason=text, error=code)


def _stage_item(
    item: ExportItem,
    plan: ExportPlan,
    roots: RootMap,
    staging: Path,
    index: int,
    created: list[Path],
    cancel_check: Callable[[], bool] | None,
) -> ExportItem:
    """先复核整组成员（含未选成员）指纹，再复制到暂存并读回校验；失败项不进入提交。"""
    expected = item.scan.sha256
    assert expected is not None
    for member in plan.groups.get(item.source, ()):
        if member.source == item.source:
            continue
        try:
            verify_scan_fingerprint(roots, member, cancel_check=cancel_check)
        except ScanInputChanged:
            return _failed(item, "group_changed", "同组成员已变化，人工决定依据失效；请重新审阅")
        except OSError as error:
            return _failed(
                item, "group_changed", f"同组成员无法复核（{_describe(error)}）；请重新审阅"
            )
    staged = staging / f"{index:04d}.part"
    created.append(staged)
    try:
        with staged.open("xb") as stream:
            streamed = stream_scan_copy(roots, item.scan, stream.write, cancel_check=cancel_check)
            stream.flush()
            os.fsync(stream.fileno())
    except ScanInputChanged:
        return _failed(item, "source_changed", "来源在预览后已变化，未导出；请重新审阅")
    except OSError as error:
        return _failed(item, "write_failed", f"暂存复制失败（{_describe(error)}）")
    if streamed != expected:
        return _failed(item, "source_changed", "来源在复制过程中已变化，未导出；请重新审阅")
    try:
        readback = _hash_file(staged, cancel_check)
    except OSError as error:
        return _failed(item, "verify_failed", f"暂存副本读回失败（{_describe(error)}）")
    if readback != expected:
        return _failed(item, "verify_failed", "暂存副本校验不一致，未导出")
    return item


def _resolve(item: ExportItem, state: TargetState, digest: str | None, detail: str) -> ExportItem:
    """按计划态解释执行时的目标状态：预览里的新增可退化为同哈希/冲突，但预览里的
    冲突或同哈希绝不升级为写入；目标被删也要求重新预览。"""
    if item.status == "publish":
        status: ExportStatus = _PLAN_STATUS[state]
    elif item.status == "exists_same":
        status = _SAME_STATUS[state]
    else:
        status = "exists_same" if state == "same" else "conflict"
    if status == "unprocessed":
        return replace(
            item,
            status="unprocessed",
            reason_code="target_changed",
            reason=f"{item.reason}；目标在预览后已不存在，未写入；请重新预览",
            target_sha256=digest,
        )
    if status == item.status:
        if item.status == "conflict" and state == "new":
            # 预览时的冲突目标被删：不升级为写入，说明原因并要求重新预览。
            return replace(
                item,
                target_sha256=digest,
                reason=f"{item.reason}；目标在预览后已不存在，仍按预览冲突处理，未写入；请重新预览",
            )
        return replace(item, target_sha256=digest)
    note = (
        detail if state != "new" or status != "conflict" else f"{detail}；仍按预览冲突处理，未写入"
    )
    return replace(
        item, status=status, target_sha256=digest, reason=f"{item.reason}；执行时：{note}"
    )


def _commit_item(
    export_dir: Path,
    item: ExportItem,
    staged: Path,
    cancel_check: Callable[[], bool] | None,
) -> ExportItem:
    """提交前复核 export_dir、publish 自身与目标父级链，再最终检查并无覆盖重命名。"""
    assert item.target is not None and item.scan.sha256 is not None
    publish_dir = export_dir / PUBLISH_DIR
    try:
        _ensure_real_dir_chain(export_dir, publish_dir, cancel_check)
        target = _target_path(export_dir, item.target)
        _ensure_real_dir_chain(publish_dir, target.parent, cancel_check)
        state, existing = _inspect_target(target, item.scan.sha256, cancel_check)
        if state == "new":
            try:
                rename_no_replace(staged, target)
            except FileExistsError:
                state, existing = _inspect_target(target, item.scan.sha256, cancel_check)
    except OSError as error:
        return _failed(item, "commit_failed", f"提交失败，未写出（{_describe(error)}）")
    if state == "new":
        return replace(item, status="published", target_sha256=item.scan.sha256)
    status: ExportStatus = "exists_same" if state == "same" else "conflict"
    return replace(
        item,
        status=status,
        target_sha256=existing,
        reason=f"{item.reason}；{_TARGET_DETAIL[state]}",
    )


def _cleanup_staging(staging: Path, created: Sequence[Path]) -> list[str]:
    """只删除本次创建的文件并 rmdir 空目录；不做递归删除，失败逐条记录以便追溯。"""
    errors: list[str] = []
    for path in created:
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            errors.append(f"暂存文件 {path.name} 删除失败：{_describe(error)}")
    try:
        staging.rmdir()
    except OSError as error:
        errors.append(f"暂存目录删除失败：{_describe(error)}")
    return errors


def _fallback_report_path(path: Path, stamp: str, serial: int) -> Path:
    """带时间戳（同秒再带序号）的备用报告名；限制 UTF-8 字节长度，长中文名也能落盘。"""
    suffix = f"-{stamp}" + (f"-{serial}" if serial else "") + ".jsonl"
    budget = _REPORT_NAME_MAX_BYTES - len(suffix.encode("utf-8"))
    stem = path.stem.encode("utf-8")[:budget].decode("utf-8", "ignore")
    return path.with_name(f"{stem}{suffix}")


def _write_report(
    rows: Iterator[str],
    staging: Path,
    path: Path,
    created: list[Path],
    cancel_check: Callable[[], bool] | None,
) -> Path:
    """先写暂存再排他重命名进 reports/；同名已存在（如补完上次取消的批次）时
    落到带时间戳的名字，失败时删除自己的临时文件。不可编码的文件名字符按 JSON 转义
    （同决定文件写入器），合法的本机文件名不会在提交后丢报告。"""
    temp = staging / f"report-{len(created)}.jsonl"
    created.append(temp)
    try:
        with temp.open("x", encoding="utf-8", errors="backslashreplace", newline="\n") as stream:
            for row in rows:
                check_cancel(cancel_check)
                stream.write(row + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        stamp = time.strftime("%Y%m%d-%H%M%S")
        # 同秒内连续补写时秒级时间戳会撞名：继续按序号排他尝试，始终不覆盖旧报告。
        for attempt in range(_REPORT_NAME_ATTEMPTS):
            fallback = path if attempt == 0 else _fallback_report_path(path, stamp, attempt - 1)
            try:
                rename_no_replace(temp, fallback)
                return fallback
            except FileExistsError:
                continue
        raise FileExistsError(errno.EEXIST, "备用报告名已用尽", str(path))
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink(missing_ok=True)
        raise


@contextmanager
def _export_lock(export_dir: Path, cancel_check: Callable[[], bool] | None) -> Iterator[None]:
    """导出目录级跨进程排他锁，覆盖批次核对、文件提交与报告落盘：两个执行器不能都
    通过旧报告/publish 检查后把不同选版混进同一批次。sidecar 若是链接或非普通文件则
    拒绝（否则两个进程可能各锁各的文件）；等待期间仍响应取消，超时按拒绝处理。"""
    target = export_dir / _EXPORT_LOCK_SIDECAR
    sidecar = lock_path_for(target)
    if os.path.lexists(sidecar):
        info = sidecar.lstat()
        if not stat.S_ISREG(info.st_mode) or _is_link(info):
            raise ValueError("导出目录的事务锁文件是链接或非普通文件，拒绝导出")
    deadline = time.monotonic() + _EXPORT_LOCK_TIMEOUT_SECONDS
    stack = contextlib.ExitStack()
    while True:
        # 分片等待：每次最多等一小段就回来响应取消，总时长有界。
        check_cancel(cancel_check)
        remaining = deadline - time.monotonic()
        try:
            stack.enter_context(
                file_transaction_lock(
                    target, timeout=min(_EXPORT_LOCK_POLL_SECONDS, max(remaining, 0.0))
                )
            )
            break
        except TimeoutError:
            if remaining <= 0:
                raise ValueError(
                    f"导出目录正被另一个导出使用（已等待 {int(_EXPORT_LOCK_TIMEOUT_SECONDS)} 秒）；"
                    "请等待其完成、稍后重试或使用独立的新批次目录"
                ) from None
    try:
        check_cancel(cancel_check)
        yield
    finally:
        stack.close()


def execute_export(
    plan: ExportPlan,
    roots: RootMap,
    *,
    report_name: str = DEFAULT_REPORT_NAME,
    progress: Callable[[int, int, str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> ExportResult:
    """预览确认后的执行：整批复核暂存 → 目标明细 → 排他提交 → 写报告。

    已有批次（reports/ 内任一报告）时只允许同计划重跑：同哈希跳过并沿用已有报告
    （标注 ``report_reused``，不视为新结果），或补完上次取消时未提交的项；选版、
    来源指纹、人工分组/复核结论或 publish 现有集合与计划不一致时在提交任何文件前
    拒绝。取消（含 CLI 的 ``KeyboardInterrupt``）时保留已提交副本、清理暂存，并落盘
    已提交清单。待定/未选只是正常跳过。
    """
    report_name = validate_report_name(report_name)
    export_dir = check_export_location(roots, plan.export_dir)
    check_cancel(cancel_check)
    config = plan.config
    candidates = plan.candidates
    if not plan.has_selection:
        if progress is not None:
            progress(1, 1, "没有可导出的代表项")
        return ExportResult(plan.items, None, False, False, (), config)

    def tick(current: int, total: int, message: str) -> None:
        if progress is not None:
            progress(current, total, message)

    try:
        anchor = _nearest_existing(export_dir)
        _ensure_real_dir_chain(anchor, export_dir, cancel_check)
        _ensure_real_dir_chain(export_dir, export_dir / PUBLISH_DIR, cancel_check)
        _ensure_real_dir_chain(export_dir, export_dir / REPORTS_DIR, cancel_check)
    except OSError as error:
        raise ValueError(f"导出目录无法建立或经过链接（{_describe(error)}）") from error
    check_export_location(roots, export_dir)
    # 持锁区间覆盖批次核对、文件提交与报告落盘：并发的另一个执行器要么等锁后被批次检查
    # 拒绝，要么超时报错，不能把不同选版混进同一批次。
    with _export_lock(export_dir, cancel_check):
        publish_dir, reports_dir = export_dir / PUBLISH_DIR, export_dir / REPORTS_DIR
        # 已有批次判定：报告头（规则版本、来源根、分类配置）与条目（选版、指纹、分组、
        # 复核、命名字段）都须与当前一致；publish 现有集合必须全部属于当前计划。
        previous, loaded = _load_reports(_list_reports(reports_dir))
        if previous:
            _check_headers(loaded, plan, config)
            _check_previous_batch(previous, plan)
        _check_existing_batch(_walk_publish(publish_dir, cancel_check), plan)
        report_path = reports_dir / report_name
        outcomes = list(plan.items)
        positions = {item.source: index for index, item in enumerate(outcomes)}
        conflicts = plan.conflicts
        staging = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=export_dir))
        created: list[Path] = []
        staged: dict[SourceRef, Path] = {}
        cancelled = False
        try:
            try:
                # 阶段一：整批复核（含同组未选成员）、复制到暂存并读回校验。
                for index, item in enumerate(candidates):
                    check_cancel(cancel_check)
                    outcome = _stage_item(item, plan, roots, staging, index, created, cancel_check)
                    outcomes[positions[item.source]] = outcome
                    if outcome.status != "failed":
                        staged[item.source] = staging / f"{index:04d}.part"
                    tick(index + 1, len(candidates), f"复核并暂存 {item.source.relative_path}")
                # 阶段二：只读检查目标；预览里的冲突只复查，不升级为写入。
                reviewed = [*staged, *(item.source for item in conflicts)]
                for index, source in enumerate(reviewed):
                    check_cancel(cancel_check)
                    item = outcomes[positions[source]]
                    state, digest, detail = _inspect_item(export_dir, item, cancel_check)
                    outcomes[positions[source]] = _resolve(item, state, digest, detail)
                    tick(index + 1, len(reviewed), f"检查目标 {source.relative_path}")
                if previous:
                    _check_rerun(previous, [outcomes[positions[source]] for source in reviewed])
                # 阶段三：提交新增项；同哈希跳过、冲突不覆盖。
                commits = [
                    outcomes[positions[source]]
                    for source in staged
                    if outcomes[positions[source]].status == "publish"
                ]
                for index, item in enumerate(commits):
                    check_cancel(cancel_check)
                    outcome = _commit_item(export_dir, item, staged[item.source], cancel_check)
                    outcomes[positions[item.source]] = outcome
                    tick(index + 1, len(commits), f"提交 {item.source.relative_path}")
            except (ScanCancelled, KeyboardInterrupt):
                # CLI 的 Ctrl+C 与协作取消走同一收尾：保留已提交副本、清理暂存、落盘清单，
                # 不留下无报告的半成品批次。
                cancelled = True
            if cancelled:
                outcomes = [
                    replace(
                        item, status="unprocessed", reason_code="cancelled", reason="已取消，未提交"
                    )
                    if item.status == "publish"
                    else item
                    for item in outcomes
                ]
            items = tuple(outcomes)
            committed = sum(item.status == "published" for item in items)
            report: Path | None = None
            reused = False
            # 只有纯跳过（无失败、无未处理、无取消）才算同一批次沿用旧报告；失败或变化的
            # 重跑必须落盘本次结果，不能冒充“全部同哈希”。
            pure_skip = bool(previous) and not any(
                item.status in ("published", "failed", "unprocessed") for item in items
            )
            complete: Path | None = None
            header = _Header.current(plan, config)
            if cancelled and not committed:
                pass
            elif (
                pure_skip
                and (complete := _complete_report(loaded, items, report_path, header)) is not None
            ):
                # 纯重跑：全部同哈希跳过或同样的冲突，沿用能完整代表本次结果的已有报告。
                reused = True
                report = complete
                tick(len(candidates), len(candidates), "同一批次与已有报告一致，全部跳过")
            else:
                # 首次运行、补完、中途取消，或缺少完整清单的纯重跑：都落盘本次报告。
                rows = _report_rows(
                    ExportResult(items, report_path, cancelled, False, (), config),
                    plan,
                    report_name,
                )
                try:
                    _ensure_real_dir_chain(export_dir, reports_dir, None)
                    report = _write_report(
                        rows, staging, report_path, created, None if cancelled else cancel_check
                    )
                except (ScanCancelled, KeyboardInterrupt):
                    # 报告写入阶段取消（含 CLI 键盘中断）：已提交的副本保留，清单不设取消
                    # 检查地写完。
                    cancelled = True
                    report = _write_report(
                        _report_rows(
                            ExportResult(items, report_path, True, False, (), config),
                            plan,
                            report_name,
                        ),
                        staging,
                        report_path,
                        created,
                        None,
                    )
                except OSError as error:
                    raise ValueError(
                        f"导出报告写入失败，已提交 {committed} 个文件（{_describe(error)}）"
                    ) from error
        finally:
            cleanup_errors = _cleanup_staging(staging, created)
        return ExportResult(items, report, cancelled, reused, tuple(cleanup_errors), config)
