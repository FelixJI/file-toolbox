"""按发票号码去重。三策略:keep_all / dedupe / mark。

去重键 = invoice_number。同号只有业务字段可比一致时才是真正的转发件,保留优先级
更高的来源(parse_method: xml > ofd > pdf),同级取首个。

票号缺失,或同号的含税/不含税/税额、购销方税号、开票日期任一非空值互相不一致,
整组进入待核对(review_reason 非空):不按优先级选票,也不计入被去掉列表。
单一来源缺字段不构成矛盾;金额按精确数值比较(1130.0 与 1130.00 等值),日期只比年月日
(各来源写法不同),文本去首尾空白。
"""

import re
from datetime import date
from decimal import Decimal, InvalidOperation

from file_toolbox.core.invoice.types import Invoice

KEEP_ALL = "keep_all"
DEDUPE = "dedupe"
MARK = "mark"

# 解析方式优先级(数值越小优先级越高)
_METHOD_PRIORITY = {"xml": 0, "ofd": 1, "pdf": 2}

# 同号比对字段:(属性, 中文名, 比较方式)。任意两份非空值不同即为矛盾。
_COMPARE_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("amount_with_tax", "价税合计", "amount"),
    ("amount_without_tax", "不含税金额", "amount"),
    ("tax_amount", "税额", "amount"),
    ("seller_tax_id", "销售方税号", "text"),
    ("buyer_tax_id", "购买方税号", "text"),
    ("issue_date", "开票日期", "date"),
)

MISSING_NUMBER_REASON = "缺少发票号码，无法核对是否重复"

# 各来源日期写法不同:XML 原文、OFD 常带时分秒、PDF 已归一。比对只看年月日。
_DATE_RE = re.compile(
    r"(?P<day>\d{8}|\d{4}(?P<sep>[-./])\d{1,2}(?P=sep)\d{1,2}|\d{4}年\d{1,2}月\d{1,2}日)"
    r"(?:[ T](?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"
)


def _method_rank(method: str) -> int:
    """返回解析方式优先级,未知方式排最后。"""
    return _METHOD_PRIORITY.get(method, 99)


def _comparable(raw: str, kind: str) -> Decimal | str:
    """金额按 Decimal 精确比较,日期只看年月日,其余按去空白后的文本。"""
    raw = raw.strip()
    if kind == "amount":
        try:
            value = Decimal(raw)
            return value if value.is_finite() else raw
        except InvalidOperation:
            pass  # 非数值写法按原文比较
    # 只解析完整日期，不能把紧凑日期的后四位和时间截成另一年。
    if kind == "date" and (found := _DATE_RE.fullmatch(raw)):
        day = found["day"]
        parts = [day[:4], day[4:6], day[6:]] if day.isdecimal() else re.findall(r"\d+", day)
        try:
            return date(int(parts[0]), int(parts[1]), int(parts[2])).isoformat()
        except ValueError:
            return raw
    return raw


def _review_reason(group: list[Invoice]) -> str:
    """同组票据无法确认为同一张票时返回原因,否则空串。"""
    if not any(char.isalnum() for char in group[0].invoice_number):
        return MISSING_NUMBER_REASON
    if len(group) == 1:
        return ""
    # 只为展示选择简短、稳定的来源，保留票据仍按解析优先级和输入顺序。
    examples = sorted(group, key=lambda i: (len(i.source_file), i.source_file))
    conflicts: list[str] = []
    for attr, label, kind in _COMPARE_FIELDS:
        # 每个字段只举两个不同的例子。每份原值已逐行列出，重复整组会撑爆单元格。
        first: tuple[Decimal | str, str] | None = None
        for inv in examples:
            raw: str = getattr(inv, attr).strip()
            if not raw:
                continue
            value = _comparable(raw, kind)
            example = f"{inv.source_file}={raw}"
            if first is None:
                first = value, example
            elif value != first[0]:
                detail = f"{first[1]}、{example}"
                if len(detail) > 180:
                    detail = "请对照各行原值"
                conflicts.append(f"{label}不一致（{detail}）")
                break
    if not conflicts:
        return ""
    return "；".join(conflicts)


def dedupe_invoices(
    invoices: list[Invoice], strategy: str = KEEP_ALL
) -> tuple[list[Invoice], list[Invoice]]:
    """按策略去重,返回 (保留列表, 被去掉/标记列表)。

    - keep_all(及未知策略):原样返回,不标记。
    - dedupe:真正转发件保留最高优先级一条,其余进 duplicates。
    - mark:全部保留,明确重复的同号中除最高优先级外标记 is_duplicate=True。
    - 待核对整组留在保留列表并写 review_reason,dedupe 不选票、不移除,
      因此保留列表与去掉列表合计始终等于输入,不会静默丢票。
    """
    if strategy not in (DEDUPE, MARK):
        return list(invoices), []

    # 按发票号码分组,保持首次出现顺序
    groups: dict[str, list[Invoice]] = {}
    order: list[str] = []
    for inv in invoices:
        inv.is_duplicate = False
        inv.review_reason = ""
        if inv.invoice_number not in groups:
            groups[inv.invoice_number] = []
            order.append(inv.invoice_number)
        groups[inv.invoice_number].append(inv)

    kept: list[Invoice] = []
    dups: list[Invoice] = []
    for num in order:
        grp = groups[num]
        reason = _review_reason(grp)
        if reason:
            for inv in grp:
                inv.review_reason = reason
            kept.extend(grp)
            continue
        # 选优先级最高(数字最小);同优先级取索引最小(首个)
        best = min(range(len(grp)), key=lambda i: _method_rank(grp[i].parse_method))
        if strategy == MARK:
            for i, inv in enumerate(grp):
                inv.is_duplicate = i != best
            kept.extend(grp)
        else:
            kept.append(grp[best])
            dups.extend(grp[:best] + grp[best + 1 :])
    return kept, dups
