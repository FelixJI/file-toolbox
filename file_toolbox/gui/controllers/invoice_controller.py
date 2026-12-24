"""发票识别 Tab 控制器:把 UI 无关的纯逻辑从 InvoiceTab 收口。

不 import PySide6 —— 这样映射/状态串等逻辑可无 Qt 单测。
对应 View 层 file_toolbox.gui.dialogs.invoice_tab.InvoiceTab 仅做控件读写与编排。
历史记录构建已下沉 InvoiceService.export(本控制器不再含 build_history_record)。
"""

from __future__ import annotations

from collections.abc import Sequence

from file_toolbox.core.invoice.dedupe import DEDUPE, KEEP_ALL, MARK
from file_toolbox.core.invoice.types import Invoice


class InvoiceController:
    """发票识别 Tab 的纯逻辑层。

    - 去重策略:下拉框索引 → KEEP_ALL/DEDUPE/MARK 常量。
    - 格式:三个单选按钮状态 → "excel"/"json"/"both" 字符串。
    - 状态串:解析计数 → 摘要文本;有待核对时单独计数。
    - 待核对提示:逐票列出票号、来源与原因,供 View 弹窗与任务中心复用。
    """

    # 下拉框 addItems 顺序:keep_all(不处理) / dedupe(去重) / mark(标色)
    _DEDUPE_BY_INDEX = [KEEP_ALL, DEDUPE, MARK]

    def dedupe_strategy(self, index: int) -> str:
        """下拉框索引映射为去重策略常量。索引越界(含负数)时抛 IndexError。

        显式拒绝负数:Python 列表负索引会让 -1/-2 静默返回末位策略,与「越界抛错」
        契约相悖(真实下拉框不会给负数,但锁死契约防回归)。
        """
        if index < 0 or index >= len(self._DEDUPE_BY_INDEX):
            raise IndexError(f"去重策略索引越界: {index}")
        return self._DEDUPE_BY_INDEX[index]

    def format(self, json_checked: bool, both_checked: bool) -> str:
        """根据单选按钮状态返回格式字符串,与原 InvoiceTab._format 行为一致。"""
        if json_checked:
            return "json"
        if both_checked:
            return "both"
        return "excel"

    def format_status(
        self,
        invoice_count: int,
        duplicate_marked: int,
        dedupe_removed: int,
        failed: int,
        pending: int = 0,
    ) -> str:
        """解析完成后的状态摘要文本。

        invoice_count 是可导出条数(dedupe 下待核对不混入,mark 下仍保留在内);
        pending > 0 时在「失败」前追加待核对计数,正常结果措辞不含待核对。
        """
        review = f" | 待核对 {pending}" if pending else ""
        return (
            f"可导出 {invoice_count} | 重复标记 {duplicate_marked} | "
            f"去重移除 {dedupe_removed}{review} | 失败 {failed}"
        )

    def pending_notice(self, pending: Sequence[Invoice]) -> str:
        """仅列少量示例，完整的逐票原因保留在结果表中。"""
        lines = [f"{len(pending)} 条发票待核对，未按重复处理，请核对原件："]
        for inv in pending[:3]:
            text = f"{inv.invoice_number or '无票号'} | {inv.source_file} | {inv.review_reason}"
            lines.append(text if len(text) <= 180 else text[:177] + "…")
        lines.append("请在表格「核对说明」列查看全部原因，悬停可看完整内容。")
        return "\n".join(lines)
