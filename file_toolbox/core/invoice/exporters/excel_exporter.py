"""Excel 双 Sheet 导出。Sheet1 发票汇总(一行一发票),Sheet2 明细清单(一行一明细)。

重复行(is_duplicate=True)标浅黄底。仅存在待核对(缺票号或同号字段冲突)时追加
Sheet「待核对」:逐票列出原件来源、矛盾字段与可比金额,便于回原件核对。openpyxl 延迟导入,
缺依赖给友好提示。
"""

from collections.abc import Sequence
from pathlib import Path

from file_toolbox.core.invoice.types import Invoice
from file_toolbox.core.output_file import write_numbered_output

try:
    from openpyxl import Workbook
    from openpyxl.cell import Cell
    from openpyxl.styles import PatternFill
    from openpyxl.worksheet.worksheet import Worksheet
except ImportError as e:  # pragma: no cover
    # 仅在未安装 openpyxl[invoice] extra 时触发;测试环境始终已装,不可达。
    raise ImportError("Excel 导出需要 openpyxl: pip install 'file-toolbox[invoice]'") from e


_DUP_FILL = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")

# Sheet1 列定义
_SUMMARY_HEADERS = [
    "发票号码",
    "发票类型",
    "开票日期",
    "销售方名称",
    "销售方税号",
    "购买方名称",
    "购买方税号",
    "不含税金额",
    "税额",
    "价税合计",
    "大写金额",
    "开票人",
    "备注",
    "来源文件",
    "解析方式",
]

# Sheet2 列定义
_DETAIL_HEADERS = [
    "发票号码",
    "项目名称",
    "规格型号",
    "单位",
    "数量",
    "单价",
    "金额",
    "税率",
    "税额",
]

# 待核对清单列:定位原件 + 原因 + 可核对字段
_PENDING_HEADERS = [
    "发票号码",
    "来源文件",
    "解析方式",
    "待核对原因",
    "开票日期",
    "销售方税号",
    "购买方税号",
    "不含税金额",
    "税额",
    "价税合计",
]


def _pending_row(inv: Invoice) -> list[str]:
    return [
        inv.invoice_number,
        inv.source_file,
        inv.parse_method,
        inv.review_reason,
        inv.issue_date,
        inv.seller_tax_id,
        inv.buyer_tax_id,
        inv.amount_without_tax,
        inv.tax_amount,
        inv.amount_with_tax,
    ]


def _summary_row(inv: Invoice) -> list[str]:
    return [
        inv.invoice_number,
        inv.invoice_type,
        inv.issue_date,
        inv.seller_name,
        inv.seller_tax_id,
        inv.buyer_name,
        inv.buyer_tax_id,
        inv.amount_without_tax,
        inv.tax_amount,
        inv.amount_with_tax,
        inv.amount_chinese,
        inv.drawer,
        inv.remark,
        inv.source_file,
        inv.parse_method,
    ]


def _append_invoice_row(ws: Worksheet, values: list[str], is_duplicate: bool) -> None:
    cells = []
    for value in values:
        cell = Cell(ws, value=value)
        cell.data_type = "s"
        if is_duplicate:
            cell.fill = _DUP_FILL
        cells.append(cell)
    ws.append(cells)


def export_excel(
    invoices: list[Invoice], output_path: Path, *, pending: Sequence[Invoice] = ()
) -> Path:
    """导出为双 Sheet Excel;有待核对时追加「待核对」页。返回输出路径。"""
    output_path = Path(output_path)
    if output_path.is_dir():
        raise IsADirectoryError("同名文件夹已存在，请换一个导出位置。")
    wb = Workbook()

    # Sheet1 发票汇总
    ws1 = wb.active
    ws1.title = "发票汇总"
    ws1.append(_SUMMARY_HEADERS)
    for inv in invoices:
        _append_invoice_row(ws1, _summary_row(inv), inv.is_duplicate)

    # Sheet2 明细清单
    ws2 = wb.create_sheet("明细清单")
    ws2.append(_DETAIL_HEADERS)
    for inv in invoices:
        for item in inv.items:
            _append_invoice_row(
                ws2,
                [
                    inv.invoice_number,
                    item.name,
                    item.spec,
                    item.unit,
                    item.quantity,
                    item.unit_price,
                    item.amount,
                    item.tax_rate,
                    item.tax_amount,
                ],
                inv.is_duplicate,
            )

    # 待核对清单:正常结果沿用原双 Sheet 结构,仅异常时新增
    if pending:
        ws3 = wb.create_sheet("待核对")
        ws3.append(_PENDING_HEADERS)
        for inv in pending:
            _append_invoice_row(ws3, _pending_row(inv), False)

    return write_numbered_output(output_path, wb.save)
