"""统一工具登记:名称、稳定 ID、分类、历史与 GUI 入口的单一事实源。

本模块必须保持纯 Python:不得导入 Qt/任何 GUI 模块,也不得触发 Office/
Pandoc 探测或网络请求——CLI、metadata 与打包脚本都在启动链上读取它。
GUI 页面只以 ``gui_module``/``gui_class`` 字符串形式登记,真正的导入延迟
到首次切页时由 ``file_toolbox.gui.tab_factory`` 执行;新增普通 GUI 工具
只需编写其功能模块并在此登记一行,主窗口/历史/打包不再各写一份清单。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class ToolCategory(StrEnum):
    """工具分类:业务页参与业务锁与关闭收尾,系统页(关于,内嵌更新面板)保持可用。"""

    BUSINESS = "business"
    SYSTEM = "system"


@dataclass(frozen=True)
class OfficeAppNeed:
    """工具对一类 Office 应用的按需声明(纯数据,不含检测)。

    kind: word/excel/ppt,对应 EngineManager 的应用类别(ProgID 见其 _APP_CONFIG)。
    suffixes: 需要该应用的文件后缀(小写);不在任何 need.suffixes 内的类型为
        纯文件路径(不启动 Office)。声明只描述"按操作/文件类型的需要",运行期
        可用/缺失/检测失败由 core.office_capability 查询注册表预筛得出,注册
        存在不冒称真实转换验证。
    engines: 该工具的适配器实际支持的引擎套件("office"=MS ProgID,"wps"=WPS
        ProgID)。默认仅 MS——与 batch_replace/file_converter/考勤的现状一致;
        PDF 转换链有转换期 ProgID 回退,声明为 MS+WPS。能力展示/自测前置判定
        按此集合过滤,不为修提示扩大 WPS 业务支持。
    """

    kind: str
    suffixes: tuple[str, ...]
    engines: tuple[str, ...] = ("office",)


class NavigationGroup(StrEnum):
    """侧栏展示分组（与业务锁使用的 ToolCategory 无关），声明顺序即显示顺序。"""

    FILES = "文件管理"
    DOCUMENTS = "文档处理"
    TABLES = "表格处理"
    INVOICES = "票据处理"


# 系统页稳定 ID:主窗口导航/登记查找按 ID 定位,不依赖页面序号。
# 更新功能内嵌于关于页(update_tab.UpdateTab 面板),不再是独立标签页。
ABOUT_TOOL_ID = "about"


@dataclass(frozen=True)
class ToolSpec:
    """单个工具的登记项(页面、历史与 CLI 能力的唯一来源)。

    tool_id: 稳定标识;业务工具的历史键与之一致。
    label: 工具显示名(保留既有名称)。
    capability: 能力名(关于页简介/CLI help 的组成单元)。
    gui_module / gui_class: GUI 页模块与类名,供懒工厂 importlib 导入。
    attr: 主窗口保存页面实例的属性名(懒构造登记/业务锁/关闭收尾)。
    category: 业务/系统分类。
    history_key: 历史记录键(None = 无历史按钮)。
    cli_command: 真实 CLI 子命令名(None = 仅 GUI,如考勤汇总)。
    summary: 历史记录一行摘要的纯函数(None = 回落 str(data)[:40])。
    """

    tool_id: str
    label: str
    capability: str
    gui_module: str
    gui_class: str
    attr: str
    category: ToolCategory
    history_key: str | None = None
    cli_command: str | None = None
    summary: Callable[[Mapping[str, object]], str] | None = None
    # 按需外部能力声明(纯元数据):Office 应用类别与关联后缀、内置 Pandoc 依赖。
    # 默认空 = 纯文件工具(rename/mkdir/invoice/excel_merge/pdf_sort/plan_schedule
    # 及系统页),不因任何引擎缺失受影响。
    office_needs: tuple[OfficeAppNeed, ...] = ()
    requires_pandoc: bool = False
    # 仅展示数据，不影响历史、CLI 与业务锁；同组同序时保留登记相对顺序。
    group: NavigationGroup = NavigationGroup.FILES
    order: int = 0
    icon_name: str = "document"
    description: str = ""
    keywords: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# 历史摘要纯函数:只读 JSONL 记录 data(Mapping),不导入业务服务;
# 确需 len 的值按实际容器类型窄化。
# ---------------------------------------------------------------------------


def _rename_summary(data: Mapping[str, object]) -> str:
    mapping = data.get("rename_map", {})
    n = len(mapping) if isinstance(mapping, dict) else 0
    remaining = data.get("undo_remaining")
    suffix = f", 剩余 {len(remaining)} 个待撤销" if isinstance(remaining, list) else ""
    return f"{n} 个文件" + suffix


def _replace_summary(data: Mapping[str, object]) -> str:
    files = data.get("files", [])
    return f"{len(files) if isinstance(files, list) else 0} 个文件"


def _pdf_summary(data: Mapping[str, object]) -> str:
    files = data.get("files", [])
    ok = data.get("success", 0)
    return f"{ok}/{len(files) if isinstance(files, list) else 0} 个成功"


def _mkdir_summary(data: Mapping[str, object]) -> str:
    created = data.get("created", 0)
    skipped = data.get("skipped", 0)
    strategy = data.get("strategy", "?")
    root = data.get("root", "")
    return f"新建 {created}, 跳过 {skipped} [{strategy}] {root}"


def _invoice_summary(data: Mapping[str, object]) -> str:
    inv = data.get("invoice_count", 0)
    files = data.get("file_count", 0)
    fmt = data.get("fmt", "?")
    return f"{inv} 张发票 / {files} 文件 [{fmt}]"


def _excel_merge_summary(data: Mapping[str, object]) -> str:
    sheets = data.get("sheet_count", 0)
    files = data.get("file_count", 0)
    naming = data.get("naming", "?")
    output = Path(str(data.get("output", ""))).name
    return f"{sheets} 工作表 / {files} 文件 [{naming}] → {output}"


def _attendance_summary(data: Mapping[str, object]) -> str:
    employees = data.get("employee_count", 0)
    year = data.get("year", "?")
    month = data.get("month", "?")
    output = Path(str(data.get("output", ""))).name
    return f"{year}-{month} / {employees} 人 → {output}"


def _pdf_sort_summary(data: Mapping[str, object]) -> str:
    pages = data.get("page_count", 0)
    files = data.get("file_count", 0)
    outputs = data.get("outputs", [])
    order = data.get("order", "?")
    return f"{pages} 页 / {files} 文件 [{order}] → {len(outputs) if isinstance(outputs, list) else 0} 个输出"


def _markdown_summary(data: Mapping[str, object]) -> str:
    ok = data.get("success", 0)
    files = data.get("file_count", 0)
    target = data.get("target", "?")
    mode = data.get("excel_mode")
    suffix = f" [{mode}]" if mode else ""
    return f"{ok}/{files} 个文件{suffix} → {target}"


def _document_batch_summary(data: Mapping[str, object]) -> str:
    published = data.get("published", 0)
    same = data.get("exists_same", 0)
    conflicts = data.get("conflict", 0)
    failed = data.get("failed", 0)
    export = Path(str(data.get("export_dir", ""))).name or "?"
    return f"新增 {published} / 同哈希 {same} / 冲突 {conflicts} / 失败 {failed} → {export}"


def _plan_schedule_summary(data: Mapping[str, object]) -> str:
    items = data.get("item_count", 0)
    months = data.get("month_count", 0)
    invalid = data.get("invalid_count", 0)
    output = Path(str(data.get("output", ""))).name
    return f"{items} 项点 / {months} 月(无效 {invalid}) → {output}"


# ---------------------------------------------------------------------------
# 有序登记:业务能力与名称的唯一来源(11 个业务页 + 关于内嵌更新)。
# ---------------------------------------------------------------------------

TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        tool_id="rename",
        label="重命名",
        capability="重命名",
        gui_module="file_toolbox.gui.dialogs.rename_tab",
        gui_class="FileRenamerDialog",
        attr="_rename_tab",
        category=ToolCategory.BUSINESS,
        history_key="rename",
        cli_command="rename",
        summary=_rename_summary,
        order=10,
        icon_name="rename",
        description="批量改名，预览新文件名和重名冲突。",
        keywords=(
            "重命名",
            "批量重命名",
            "改名",
            "文件名",
            "撤销",
            "前缀",
            "后缀",
            "序号",
            "日期",
            "正则",
            "模板",
        ),
    ),
    ToolSpec(
        tool_id="mkdir",
        label="建文件夹",
        capability="建文件夹",
        gui_module="file_toolbox.gui.dialogs.mkdir_tab",
        gui_class="BatchFolderCreatorDialog",
        attr="_mkdir_tab",
        category=ToolCategory.BUSINESS,
        history_key="mkdir",
        cli_command="mkdir",
        summary=_mkdir_summary,
        order=20,
        icon_name="folder",
        description="粘贴表格或名称列表，创建多级文件夹。",
        keywords=("目录", "新建多级目录", "批量建文件夹", "层级", "路径"),
    ),
    ToolSpec(
        tool_id="pdf",
        label="生成PDF",
        capability="生成 PDF",
        gui_module="file_toolbox.gui.dialogs.pdf_tab",
        gui_class="PDFGeneratorDialog",
        attr="_pdf_tab",
        category=ToolCategory.BUSINESS,
        history_key="pdf",
        cli_command="pdf",
        summary=_pdf_summary,
        group=NavigationGroup.DOCUMENTS,
        order=10,
        icon_name="pdf",
        description="图片和 Office 转 PDF，支持合并。",
        keywords=("PDF", "合并PDF", "打印", "Office", "图片", "JPG", "PNG", "WPS"),
        office_needs=(
            OfficeAppNeed("word", (".doc", ".docx"), engines=("office", "wps")),
            OfficeAppNeed("excel", (".xls", ".xlsx"), engines=("office", "wps")),
            OfficeAppNeed("ppt", (".ppt", ".pptx"), engines=("office", "wps")),
        ),
    ),
    ToolSpec(
        tool_id="replace",
        label="内容替换",
        capability="内容替换",
        gui_module="file_toolbox.gui.dialogs.replace_tab",
        gui_class="ContentReplaceDialog",
        attr="_replace_tab",
        category=ToolCategory.BUSINESS,
        history_key="replace",
        cli_command="replace",
        summary=_replace_summary,
        group=NavigationGroup.DOCUMENTS,
        order=30,
        icon_name="replace",
        description="批量查找和替换文字，写入前备份原件。",
        keywords=("查找替换", "文本", "正则", "Office", "TXT", "Markdown", "MD"),
        office_needs=(
            OfficeAppNeed("word", (".doc", ".docx")),
            OfficeAppNeed("excel", (".xls", ".xlsx")),
        ),
    ),
    ToolSpec(
        tool_id="attendance",
        label="考勤汇总",
        capability="考勤汇总",
        gui_module="file_toolbox.gui.dialogs.attendance_tab",
        gui_class="AttendanceTab",
        attr="_attendance_tab",
        category=ToolCategory.BUSINESS,
        history_key="attendance",
        cli_command=None,  # 考勤汇总当前仅 GUI,无 CLI 子命令
        summary=_attendance_summary,
        group=NavigationGroup.TABLES,
        order=20,
        icon_name="calendar",
        description="按人员汇总打卡、工时和加班记录。",
        keywords=("考勤", "工时", "打卡", "Excel"),
        office_needs=(OfficeAppNeed("excel", (".xlsx",)),),
    ),
    ToolSpec(
        tool_id="invoice",
        label="发票识别",
        capability="发票识别",
        gui_module="file_toolbox.gui.dialogs.invoice_tab",
        gui_class="InvoiceTab",
        attr="_invoice_tab",
        category=ToolCategory.BUSINESS,
        history_key="invoice",
        cli_command="invoice",
        summary=_invoice_summary,
        group=NavigationGroup.INVOICES,
        order=10,
        icon_name="receipt",
        description="识别电子发票，去重后导出汇总表。",
        keywords=("发票", "OFD", "PDF", "XML", "去重"),
    ),
    ToolSpec(
        tool_id="excel_merge",
        label="Excel合并",
        capability="Excel 合并",
        gui_module="file_toolbox.gui.dialogs.excel_merge_tab",
        gui_class="ExcelMergeTab",
        attr="_excel_merge_tab",
        category=ToolCategory.BUSINESS,
        history_key="excel_merge",
        cli_command="excel-merge",
        summary=_excel_merge_summary,
        group=NavigationGroup.TABLES,
        order=10,
        icon_name="table",
        description="合并多个工作簿，保留工作表和样式。",
        keywords=("Excel", "工作簿", "工作表", "合并", "合并表格", "xlsx", "xlsm"),
    ),
    ToolSpec(
        tool_id="pdf_sort",
        label="PDF排序",
        capability="PDF 排序",
        gui_module="file_toolbox.gui.dialogs.pdf_sort_tab",
        gui_class="PdfSortTab",
        attr="_pdf_sort_tab",
        category=ToolCategory.BUSINESS,
        history_key="pdf_sort",
        cli_command="pdf-sort",
        summary=_pdf_sort_summary,
        group=NavigationGroup.DOCUMENTS,
        order=20,
        icon_name="sort",
        description="按页面中的日期或流水号重排 PDF。",
        keywords=("PDF", "页码", "提取", "排序", "重排", "正则", "文字层"),
    ),
    ToolSpec(
        tool_id="plan_schedule",
        label="计划排布",
        capability="计划排布",
        gui_module="file_toolbox.gui.dialogs.plan_schedule_tab",
        gui_class="PlanScheduleTab",
        attr="_plan_schedule_tab",
        category=ToolCategory.BUSINESS,
        history_key="plan_schedule",
        cli_command="plan-schedule",
        summary=_plan_schedule_summary,
        group=NavigationGroup.TABLES,
        order=30,
        icon_name="schedule",
        description="按起止日期生成月度计划表。",
        keywords=("计划", "月份", "排程", "排期", "Excel", "并行"),
    ),
    ToolSpec(
        tool_id="markdown_convert",
        label="Markdown转换",
        capability="Markdown 转换",
        gui_module="file_toolbox.gui.dialogs.markdown_tab",
        gui_class="MarkdownConvertTab",
        attr="_markdown_tab",
        category=ToolCategory.BUSINESS,
        history_key="markdown_convert",
        cli_command="markdown-convert",
        summary=_markdown_summary,
        group=NavigationGroup.DOCUMENTS,
        order=40,
        icon_name="markdown",
        description="将 Markdown 转为 Word 或 Excel。",
        keywords=("Markdown", "MD", "Pandoc", "Word", "Excel", "提取表格", "docx", "xlsx"),
        requires_pandoc=True,  # 仅 docx 目标;xlsx 两种模式为纯库转换
    ),
    ToolSpec(
        tool_id="document_batch",
        label="文档整理",
        capability="文档整理与导出",
        gui_module="file_toolbox.gui.dialogs.document_batch_tab",
        gui_class="DocumentBatchTab",
        attr="_document_batch_tab",
        category=ToolCategory.BUSINESS,
        history_key="document_batch",
        cli_command="document-batch",
        summary=_document_batch_summary,
        group=NavigationGroup.DOCUMENTS,
        order=50,
        icon_name="documents",
        description="比对文档版本，选定后复制到整理目录。",
        keywords=(
            "文档归档",
            "文件整理",
            "归组",
            "版本",
            "代表",
            "导出",
            "差异",
            "审阅",
            "publish",
        ),
    ),
    ToolSpec(
        tool_id=ABOUT_TOOL_ID,
        label="关于",
        capability="关于",
        gui_module="file_toolbox.gui.dialogs.about_tab",
        gui_class="AboutTab",
        attr="_about_tab",
        category=ToolCategory.SYSTEM,
        icon_name="info",
        description="查看版本、运行信息和软件更新。",
        keywords=("版本", "关于", "更新", "代理"),
    ),
)


def spec_by_history_key(history_key: str) -> ToolSpec | None:
    """按历史键查登记项(历史对话框摘要使用;调用时读模块级 TOOL_SPECS,
    便于测试以 monkeypatch 注入 fixture 登记)。"""
    for spec in TOOL_SPECS:
        if spec.history_key == history_key:
            return spec
    return None


def spec_by_tool_id(tool_id: str) -> ToolSpec | None:
    """按稳定 ID 查登记项(GUI 页面能力提示/导航定位使用;同样读模块级
    TOOL_SPECS 以兼容测试注入)。"""
    for spec in TOOL_SPECS:
        if spec.tool_id == tool_id:
            return spec
    return None
