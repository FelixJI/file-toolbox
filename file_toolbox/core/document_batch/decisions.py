"""Explicit report/decision files. Decision loading never resolves paths from JSON."""

import errno
import json
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields, is_dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Literal, cast

from file_toolbox.core.rename_execution import rename_no_replace

from .ai_fields import FIELD_NAMES, AcceptedField, check_accepted
from .models import RootMap, SourceRef
from .review import ReviewBinding, ReviewReport, unstable_comparison
from .rules import _array, _object, _string, _unique_keys
from .scanner import check_cancel

SCHEMA_VERSION = 1
_MAX_DECISION_BYTES = 24 * 1024 * 1024
if TYPE_CHECKING:  # 仅类型标注；运行时由 relations_decisions 延迟导入避免循环
    from .relations_decisions import PairRelation
GroupState = Literal["pending", "reviewed", "supplement"]
Signature = Literal["unconfirmed", "present", "absent"]
Approval = Literal["unconfirmed", "approved", "not_approved"]
Validity = Literal["unconfirmed", "valid", "not_valid"]


@dataclass(frozen=True)
class DecisionGroup:
    members: tuple[SourceRef, ...]
    state: GroupState = "pending"
    representative: SourceRef | None = None


@dataclass(frozen=True)
class ManualReview:
    source: SourceRef
    signature: Signature = "unconfirmed"
    approval: Approval = "unconfirmed"
    validity: Validity = "unconfirmed"


@dataclass(frozen=True)
class ReviewDecisions:
    binding: ReviewBinding
    groups: tuple[DecisionGroup, ...]
    manual_reviews: tuple[ManualReview, ...] = ()
    ai_fields: tuple[AcceptedField, ...] = ()
    # #193：A → B 候选关系或人工判断（只记录，不改分组）；旧决定文件没有该字段。
    relations: "tuple[PairRelation, ...]" = ()
    """已采纳的 AI 字段（#192）；与人工值、规则值分开保存，旧版文件无此键时为空。"""


def draft_decisions(report: ReviewReport) -> ReviewDecisions:
    """No implicit representative, deletion, validity, or approval decision."""
    return ReviewDecisions(
        report.binding, tuple(DecisionGroup(group) for group in report.suggested_groups)
    )


def validate_decisions(
    report: ReviewReport, decisions: ReviewDecisions, *, roots: RootMap | None = None
) -> None:
    """Validate a partition of the current report; no silent partial application.

    传入 ``roots`` 时采纳的名称建议会按当前文件名检查扩展名（单文件根必须传根映射才能得知）。"""
    if decisions.binding != report.binding:
        raise ValueError("人工决定与当前输入、命名规则或审阅规则版本不符；请重新审阅")
    docs = {doc.scan.source: doc for doc in report.documents}
    if (
        unstable_comparison(report.requested_comparison)
        or any(
            "input_changed" in doc.extraction.issues or doc.scan.status == "changed"
            for doc in report.documents
        )
        or report.scan_summary.changed
    ):
        raise ValueError("已检测到扫描输入变化；旧人工决定不能校验，请重新扫描")
    verifiable = {
        source
        for source, doc in docs.items()
        if doc.scan.sha256 is not None
        and not {"input_changed", "read_failed"}.intersection(doc.extraction.issues)
    }
    _validate_partition(decisions.groups, decisions.manual_reviews, set(docs), verifiable)
    check_accepted(report, decisions.ai_fields, roots=roots)
    from .relations_decisions import check_pair_relations  # 延迟导入避免循环

    check_pair_relations(decisions)


def _validate_partition(
    groups: tuple[DecisionGroup, ...],
    reviews: tuple[ManualReview, ...],
    sources: set[SourceRef],
    verifiable: set[SourceRef],
) -> None:
    covered: set[SourceRef] = set()
    for group in groups:
        if not group.members or group.state not in {"pending", "reviewed", "supplement"}:
            raise ValueError("人工分组须非空且状态有效")
        if group.state == "supplement" and len(group.members) != 1:
            raise ValueError("补充协议须为独立的单成员组")
        for source in group.members:
            if source not in sources or source in covered:
                raise ValueError("人工分组引用未知来源或重复来源")
            covered.add(source)
        if group.state != "pending" and any(source not in verifiable for source in group.members):
            raise ValueError("无可核验指纹的材料必须待定，不能标为已审阅或补充协议")
        if group.representative is not None and (
            group.state == "pending"
            or group.representative not in group.members
            or group.representative not in verifiable
        ):
            raise ValueError("检索代表须属于非待定组且有可核验的扫描指纹")
    if covered != sources:
        raise ValueError("人工分组须覆盖所有材料（包括未解析材料）")
    manually_reviewed: set[SourceRef] = set()
    for review in reviews:
        if review.source not in verifiable or review.source in manually_reviewed:
            raise ValueError("人工确认须引用不同且可核验的来源")
        if (
            review.signature not in {"unconfirmed", "present", "absent"}
            or review.approval not in {"unconfirmed", "approved", "not_approved"}
            or review.validity not in {"unconfirmed", "valid", "not_valid"}
        ):
            raise ValueError("签章、审批或有效性的人工值无效")
        manually_reviewed.add(review.source)


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def _read_decision_config(path: Path) -> dict[str, object]:
    with path.open("rb") as stream:
        data = stream.read(_MAX_DECISION_BYTES + 1)
    if len(data) > _MAX_DECISION_BYTES:
        raise ValueError("人工决定文件超过大小上限")
    try:
        raw: object = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError) as error:
        raise ValueError("人工决定须为无重复键的 UTF-8 JSON") from error
    config = _object(
        raw,
        {"schema_version", "type", "binding", "groups", "manual_reviews", "ai_fields", "relations"},
        "人工决定",
    )
    version = config.get("schema_version")
    if (
        type(version) is not int
        or version != SCHEMA_VERSION
        or config.get("type") != "document_review_decisions"
    ):
        raise ValueError("人工决定类型或版本不受支持")
    return config


def _source_key(value: object) -> tuple[str, str]:
    item = _object(value, {"root_id", "relative_path"}, "来源")
    return _string(item, "root_id"), _string(item, "relative_path")


def _parse_choices(
    config: dict[str, object], source: Callable[[object], SourceRef]
) -> tuple[tuple[DecisionGroup, ...], tuple[ManualReview, ...]]:
    groups = []
    for entry in _array(config.get("groups"), "groups"):
        item = _object(entry, {"members", "state", "representative"}, "人工分组")
        state = _string(item, "state")
        if state not in ("pending", "reviewed", "supplement"):
            raise ValueError("人工分组状态无效")
        representative = item.get("representative")
        groups.append(
            DecisionGroup(
                tuple(map(source, _array(item.get("members"), "members"))),
                cast(GroupState, state),
                source(representative) if representative is not None else None,
            )
        )
    reviews = []
    for entry in _array(config.get("manual_reviews"), "manual_reviews"):
        item = _object(entry, {"source", "signature", "approval", "validity"}, "人工确认")
        signature, approval, validity = (
            _string(item, name) for name in ("signature", "approval", "validity")
        )
        if (
            signature not in ("unconfirmed", "present", "absent")
            or approval not in ("unconfirmed", "approved", "not_approved")
            or validity not in ("unconfirmed", "valid", "not_valid")
        ):
            raise ValueError("签章、审批或有效性的人工值无效")
        reviews.append(
            ManualReview(
                source(item.get("source")),
                cast(Signature, signature),
                cast(Approval, approval),
                cast(Validity, validity),
            )
        )
    return tuple(groups), tuple(reviews)


def load_decisions(path: Path, report: ReviewReport) -> ReviewDecisions:
    """Load only for a fresh, explicitly scanned report. Ignore no keys or stale entries."""
    config = _read_decision_config(path)
    # Compare value *and* JSON type (e.g. false is not 0), including field candidates.
    try:
        matches = _canonical(config.get("binding")) == _canonical(asdict(report.binding))
    except RecursionError as error:
        raise ValueError("人工决定绑定结构无效") from error
    if not matches:
        raise ValueError("人工决定与当前输入、命名规则或审阅规则版本不符；请重新审阅")
    sources = {
        (doc.scan.source.root_id, doc.scan.source.relative_path): doc.scan.source
        for doc in report.documents
    }

    def source(value: object) -> SourceRef:
        key = _source_key(value)
        if key not in sources:
            raise ValueError("人工决定含当前扫描中不存在的来源")
        return sources[key]

    groups, reviews = _parse_choices(config, source)
    accepted = []
    for entry in _array(config.get("ai_fields", []), "ai_fields"):
        item = _object(
            entry,
            {"source", "name", "value", "sha256", "model", "evidence_ids", "edited"},
            "AI 字段",
        )
        name, value, digest = (_string(item, key) for key in ("name", "value", "sha256"))
        if name not in FIELD_NAMES:
            raise ValueError("人工决定含未知的 AI 字段名")
        model = item.get("model", "")
        edited = item.get("edited", False)
        evidence = _array(item.get("evidence_ids", []), "evidence_ids")
        if (
            not isinstance(model, str)
            or not isinstance(edited, bool)
            or not all(isinstance(one, str) for one in evidence)
        ):
            raise ValueError("AI 字段的模型、证据或编辑标记无效")
        accepted.append(
            AcceptedField(
                source(item.get("source")),
                name,
                value,
                digest,
                model,
                cast(tuple[str, ...], tuple(evidence)),
                edited,
            )
        )
    relations: list[PairRelation] = []
    from .relations_decisions import parse_pair_relation  # 延迟导入避免循环

    for entry in _array(config.get("relations", []), "relations"):
        try:
            parsed = parse_pair_relation(entry)
        except ValueError as error:
            raise ValueError(f"关系决定无效：{error}") from error
        try:
            before = sources[(parsed.before.root_id, parsed.before.relative_path)]
            after = sources[(parsed.after.root_id, parsed.after.relative_path)]
        except KeyError as error:
            raise ValueError("关系决定含当前扫描中不存在的来源") from error
        relations.append(replace(parsed, before=before, after=after))
    decisions = ReviewDecisions(report.binding, groups, reviews, tuple(accepted), tuple(relations))
    validate_decisions(report, decisions)
    return decisions


def _dataclass_json(value: object) -> object:
    if not isinstance(value, type) and is_dataclass(value):
        # Stream a shallow projection, not a second deep copy of original snippets.
        return {field.name: getattr(value, field.name) for field in fields(value)}
    raise TypeError("无法序列化报告对象")


def check_new_json(output: Path) -> Path:
    """允许在请求服务前先检查输出路径。真正写入时仍须以不覆盖方式提交。"""
    output = output.absolute()
    if output.suffix.lower() != ".json" or (os.name == "nt" and os.path.isreserved(output)):
        raise ValueError("输出须为有效的新 .json 文件名")
    if os.path.lexists(output):
        raise FileExistsError(errno.EEXIST, "输出已存在，不覆盖")
    if not output.parent.is_dir():
        raise ValueError("输出目录必须已存在")
    return output


def _write_new_json(
    output: Path,
    kind: str,
    payload: dict[str, object],
    cancel: Callable[[], bool] | None,
    *,
    max_bytes: int | None = None,
) -> None:
    output = check_new_json(output)
    check_cancel(cancel)
    staging = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            errors="backslashreplace",
            newline="\n",
            prefix=".file-toolbox-",
            dir=output.parent,
            delete=False,
        ) as stream:
            staging = Path(stream.name)
            encoder = json.JSONEncoder(
                ensure_ascii=False, separators=(",", ":"), default=_dataclass_json
            )
            data = {"schema_version": SCHEMA_VERSION, "type": kind, **payload}
            size = 1  # Final newline.
            for index, chunk in enumerate(encoder.iterencode(data)):
                if index % 1024 == 0:
                    check_cancel(cancel)
                if max_bytes is not None:
                    size += len(chunk.encode("utf-8", "backslashreplace"))
                    if size > max_bytes:
                        raise ValueError("人工决定文件超过大小上限")
                stream.write(chunk)
            stream.write("\n")
        check_cancel(cancel)
        rename_no_replace(staging, output)
        staging = None
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def write_review(
    output: Path, report: ReviewReport, *, cancel_check: Callable[[], bool] | None = None
) -> None:
    """Explicit non-overwriting report write; contains sensitive original excerpts."""
    _write_new_json(output, "document_review_report", {"report": report}, cancel_check)


def write_decisions(
    output: Path,
    report: ReviewReport,
    decisions: ReviewDecisions,
    *,
    cancel_check: Callable[[], bool] | None = None,
) -> None:
    """Explicit non-overwriting decision write; no excerpts or physical root paths.

    已采纳的 AI 字段随决定一起保存（只有值、指纹与证据编号，不含正文），离线 CLI 可载入。"""
    validate_decisions(report, decisions)
    _write_new_json(
        output,
        "document_review_decisions",
        {field.name: getattr(decisions, field.name) for field in fields(decisions)},
        cancel_check,
        max_bytes=_MAX_DECISION_BYTES,
    )
