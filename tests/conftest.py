"""共享 pytest fixtures:程序化生成虚构 OFD/PDF/ZIP fixture(避免提交二进制与隐私内容)。"""

import io
import os
import threading
import zipfile
from pathlib import Path
from typing import Self

import pytest

# 强制 Qt 使用离屏平台插件(QT_QPA_PLATFORM=offscreen)。
#
# 必须在模块顶层(conftest 被 pytest import 时,早于任何 fixture)设置,而非 autouse
# fixture:QT_QPA_PLATFORM 只在 QApplication 首次构造时读取平台插件,而 GUI 测试用
# module-scoped app fixture 创建 QApplication,function-scoped autouse fixture 不保证
# 先于它执行 → 平台插件可能已固定,设值无效。
#
# 根因:PySide6 在 Windows 无桌面 CI runner 上,会话内大量 QApplication/widget 实例化
# + show()/processEvents() 走真实窗口系统,在 coverage 写报告的 atexit 阶段触发原生库
# access violation(0xC0000005);随 GUI 测试数量增加越过临界点后稳定复现。offscreen
# 绕过真实窗口系统渲染消除该崩溃,不改变测试逻辑/断言/覆盖率(Qt 官方无头测试配置)。
#
# 仅当未显式设置时注入(尊重本地开发者显式选择,如调试时用 windows/cocoa)。
if os.environ.get("QT_QPA_PLATFORM") is None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"


@pytest.fixture(scope="module")
def app():
    """仅 GUI 测试按需创建，命令行环境不预加载 Qt。"""
    widgets = pytest.importorskip("PySide6.QtWidgets")
    return widgets.QApplication.instance() or widgets.QApplication([])


@pytest.fixture(autouse=True)
def _qt_widget_gc():
    """每个测试后清理残留 Qt 顶层 widget,防止跨测试累积导致原生库崩溃。

    根因:GUI 测试(各 test_*_gui.py)每例新建 QWidget/对话框,Qt 不会立即释放已关闭
    的顶层 widget(由 GC 时机决定 deleteLater 落地)。会话内 widget 实例跨测试累积,
    在 Windows 无桌面 CI 环境下越过临界点后触发 access violation(0xC0000005),
    固定崩在后续 GUI 测试的 show()/processEvents()。本 fixture 在每例结束后主动
    deleteLater 所有非父级顶层 widget 并 flush 事件,把累积量压回零,治本。
    """
    yield
    try:
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        if app is None:
            return
        for w in app.topLevelWidgets():
            # 仅清理无父 widget 的顶层窗口(测试内临时对话框/窗口),
            # 不动主窗口等被 fixture 持有的对象(它们有引用,不会被误删)。
            if w.parent() is None:
                w.deleteLater()
        app.processEvents()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _disable_live_com_detect():
    """全局禁用 PDF Tab 构造时的实时 Office COM 检测。

    GUI 单元测试只校验控件状态与配置逻辑(各 test_*_gui.py 的 docstring 均声明
    "不触发真实 COM")。但 PDFGeneratorDialog.__init__ 会异步 Dispatch Word/WPS COM
    服务器,在无桌面/未装 Office 的测试环境触发 RPC 致命异常(0x800706ba/be),
    污染进程退出。置此环境变量让对话框跳过 Dispatch,仅用缓存/占位信息。
    """
    old = os.environ.get("FILE_TOOLBOX_NO_COM_DETECT")
    os.environ["FILE_TOOLBOX_NO_COM_DETECT"] = "1"
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("FILE_TOOLBOX_NO_COM_DETECT", None)
        else:
            os.environ["FILE_TOOLBOX_NO_COM_DETECT"] = old


# --- Office ProgID 的 COM 类绑定(单测固定形态,不读本机注册表) ---
# CLSID 取自真实机器的 HKCR:微软三个应用服务器的 CLSID 各版本固定;WPS 的三个
# ProgID(KWPS/Ket/KWPP.Application)各有自己的 CLSID。这里独立抄录而不引用产品
# 常量,产品常量写错时默认夹具对不上,用例会失败。
_MS_APPLICATION_CLSIDS = {
    "Word.Application": "{000209ff-0000-0000-c000-000000000046}",
    "Excel.Application": "{00024500-0000-0000-c000-000000000046}",
    "PowerPoint.Application": "{91493441-5a91-11cf-8700-00aa0060263b}",
}
_WPS_APPLICATION_CLSIDS = {
    "Word.Application": "{000209ff-0000-4b30-a977-d214852036ff}",  # KWPS.Application
    "Excel.Application": "{45540001-5750-5300-4b49-4e47534f4655}",  # Ket.Application
    "PowerPoint.Application": "{44720441-94bf-4940-926d-4f38fecf2a48}",  # KWPP.Application
}


@pytest.fixture(autouse=True)
def _genuine_office_binding(monkeypatch):
    """默认把微软 ProgID 钉为其原厂 CLSID,单测不依赖本机装了什么。

    产品按 office_session.prog_id_clsid 判定 ProgID 实际归属,直接读 HKCR 会让
    "Word.Application 是微软的"这类既有断言随开发机的 Office/WPS 安装形态漂移。
    返回被替换前的真实解析函数,只有专门验证解析实现的用例需要用它。
    """
    from file_toolbox.common import office_session

    real_resolver = getattr(office_session, "prog_id_clsid", None)
    # raising=False 只为让同一批用例能在尚无此解析的旧实现上运行,复现"先红"。解析
    # 函数日后被改名时本夹具会失效,但不会静默:CI 机器没装 Office,真实解析会让
    # "Word.Application 是专属应用"这类断言立即失败。
    monkeypatch.setattr(office_session, "prog_id_clsid", _MS_APPLICATION_CLSIDS.get, raising=False)
    return real_resolver


@pytest.fixture
def wps_compat_mode(monkeypatch):
    """模拟 WPS「兼容第三方系统和软件」开启后的注册表。

    微软的三个 ProgID 仍登记在册,但与对应的 WPS ProgID 绑定同一个 WPS COM 类:
    Dispatch("Word.Application") 得到的是 WPS。
    """
    from file_toolbox.common import office_session

    bindings = {
        **_WPS_APPLICATION_CLSIDS,
        "KWPS.Application": _WPS_APPLICATION_CLSIDS["Word.Application"],
        "Ket.Application": _WPS_APPLICATION_CLSIDS["Excel.Application"],
        "KWPP.Application": _WPS_APPLICATION_CLSIDS["PowerPoint.Application"],
    }
    monkeypatch.setattr(office_session, "prog_id_clsid", bindings.get, raising=False)


class _FakeKey:
    """OpenKey 返回的假句柄:只认得自己打开的 ProgID。"""

    def __init__(self, prog_id: str) -> None:
        self.prog_id = prog_id

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


@pytest.fixture
def fake_hkcr(monkeypatch, _genuine_office_binding):
    """真实绑定解析 + 按真实 winreg API 形态模拟的 HKCR(注册表级场景)。

    返回 install(prog_ids):{ProgID: CLSID 默认值,或读取其 CLSID 子键时抛的异常}。
    ProgID 根键与 CLSID 子键在册,其余子键不存在。OpenKey 按路径返回句柄、
    QueryValueEx 只接受句柄——拿"根键 + 子键路径"直接读值的误用会在这里失败。
    """
    winreg = pytest.importorskip("winreg")

    from file_toolbox.common import office_session

    monkeypatch.setattr(office_session, "prog_id_clsid", _genuine_office_binding)
    state: dict[str, str | Exception] = {}

    def fake_open(root, subkey, *args, **kwargs):
        assert root == winreg.HKEY_CLASSES_ROOT
        prog_id, _, value = subkey.partition("\\")
        if prog_id not in state or value not in ("", "CLSID"):
            raise FileNotFoundError(subkey)
        if value == "CLSID" and isinstance(state[prog_id], Exception):
            raise state[prog_id]
        return _FakeKey(prog_id)

    def fake_query(handle, value_name, *args, **kwargs):
        assert isinstance(handle, _FakeKey), "QueryValueEx 只接受 OpenKey 返回的句柄"
        if value_name != "":
            raise FileNotFoundError(value_name)
        return state[handle.prog_id], winreg.REG_SZ

    monkeypatch.setattr(winreg, "OpenKey", fake_open)
    monkeypatch.setattr(winreg, "CloseKey", lambda handle: None)
    monkeypatch.setattr(winreg, "QueryValueEx", fake_query)

    def install(prog_ids: dict[str, str | Exception]) -> None:
        state.clear()
        state.update(prog_ids)

    return install


# --- 虚构 OFD 内容(XML 明文,均为占位数据) ---
OFD_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:OFD xmlns:ofd="http://www.ofdspec.org/2016" Version="1.2" DocType="OFD">
<ofd:DocBody><ofd:DocRoot>Doc_0/Document.xml</ofd:DocRoot>
<ofd:DocInfo><ofd:DocID>testdocid</ofd:DocID>
<ofd:CreationDate>2026-05-19</ofd:CreationDate>
<ofd:CustomDatas>
<ofd:CustomData Name="发票号码">99990000000000000002</ofd:CustomData>
<ofd:CustomData Name="销售方纳税人识别号">91SELLERTAXID00000X</ofd:CustomData>
<ofd:CustomData Name="购买方纳税人识别号">91BUYERTAXID00000Y</ofd:CustomData>
<ofd:CustomData Name="合计金额">2000.00</ofd:CustomData>
<ofd:CustomData Name="合计税额">260.00</ofd:CustomData>
<ofd:CustomData Name="开票日期">2026-05-19 10:00:00</ofd:CustomData>
</ofd:CustomDatas></ofd:DocInfo></ofd:DocBody></ofd:OFD>
"""

DOCUMENT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:Document xmlns:ofd="http://www.ofdspec.org/2016">
<ofd:CommonData><ofd:PageArea><ofd:PhysicalBox>0 0 210 297</ofd:PhysicalBox></ofd:PageArea></ofd:CommonData>
<ofd:Pages><ofd:Page ID="1" BaseLoc="Pages/Page_0/Content.xml"/></ofd:Pages></ofd:Document>
"""

CONTENT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:Page xmlns:ofd="http://www.ofdspec.org/2016"><ofd:Content><ofd:Layer Type="Body">
<ofd:TextObject><ofd:TextCode>电子发票（增值税专用发票）</ofd:TextCode></ofd:TextObject>
<ofd:TextObject><ofd:TextCode>名称:测试销售方有限公司</ofd:TextCode></ofd:TextObject>
<ofd:TextObject><ofd:TextCode>名称:测试购买方有限公司</ofd:TextCode></ofd:TextObject>
<ofd:TextObject><ofd:TextCode>贰仟贰佰陆拾圆整</ofd:TextCode></ofd:TextObject>
</ofd:Layer></ofd:Content></ofd:Page>
"""


def _write_ofd(tmp_path: Path, name: str, ofd_xml: str, doc_xml: str, contents: dict) -> Path:
    """通用 OFD 打包器。contents: {zip内路径: xml 文本}。"""
    p = tmp_path / name
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("OFD.xml", ofd_xml)
        zf.writestr("Doc_0/Document.xml", doc_xml)
        for path, text in contents.items():
            zf.writestr(path, text)
    p.write_bytes(buf.getvalue())
    return p


@pytest.fixture
def ofd_sample(tmp_path) -> Path:
    """生成虚构 OFD(打包 XML),返回路径。"""
    return _write_ofd(
        tmp_path,
        "sample.ofd",
        OFD_XML,
        DOCUMENT_XML,
        {"Doc_0/Pages/Page_0/Content.xml": CONTENT_XML},
    )


# --- OFD 含明细行(Content.xml 带 Boundary/X/Y 坐标的 TextObject) ---
CONTENT_XML_WITH_ITEMS = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:Page xmlns:ofd="http://www.ofdspec.org/2016"><ofd:Content><ofd:Layer Type="Body">
<ofd:TextObject Boundary="200 30 100 12"><ofd:TextCode X="200" Y="40">电子发票（增值税专用发票）</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="50 90 140 12"><ofd:TextCode X="50" Y="100">名称:测试销售方有限公司</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="300 90 140 12"><ofd:TextCode X="300" Y="100">名称:测试购买方有限公司</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="50 190 40 12"><ofd:TextCode X="50" Y="200">项目名称</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="190 190 60 12"><ofd:TextCode X="190" Y="200">规格型号</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="250 190 40 12"><ofd:TextCode X="250" Y="200">单位</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="290 190 40 12"><ofd:TextCode X="290" Y="200">数量</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="330 190 40 12"><ofd:TextCode X="330" Y="200">单价</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="380 190 40 12"><ofd:TextCode X="380" Y="200">金额</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="430 190 40 12"><ofd:TextCode X="430" Y="200">税率</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="470 190 40 12"><ofd:TextCode X="470" Y="200">税额</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="50 210 140 12"><ofd:TextCode X="50" Y="220">*交通运输设备*测试品甲</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="190 210 60 12"><ofd:TextCode X="190" Y="220">TEST-001</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="250 210 40 12"><ofd:TextCode X="250" Y="220">根</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="290 210 40 12"><ofd:TextCode X="290" Y="220">2</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="330 210 40 12"><ofd:TextCode X="330" Y="220">500</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="380 210 60 12"><ofd:TextCode X="380" Y="220">1000.00</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="430 210 40 12"><ofd:TextCode X="430" Y="220">13%</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="470 210 60 12"><ofd:TextCode X="470" Y="220">130.00</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="50 230 140 12"><ofd:TextCode X="50" Y="240">*交通运输设备*丙品</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="190 230 60 12"><ofd:TextCode X="190" Y="240">C-3</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="250 230 40 12"><ofd:TextCode X="250" Y="240">件</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="290 230 40 12"><ofd:TextCode X="290" Y="240">5</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="330 230 40 12"><ofd:TextCode X="330" Y="240">10</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="380 230 60 12"><ofd:TextCode X="380" Y="240">50.00</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="430 230 40 12"><ofd:TextCode X="430" Y="240">13%</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="470 230 60 12"><ofd:TextCode X="470" Y="240">6.50</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="50 250 40 12"><ofd:TextCode X="50" Y="260">合计</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="380 250 60 12"><ofd:TextCode X="380" Y="260">1050.00</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="470 250 60 12"><ofd:TextCode X="470" Y="260">136.50</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="50 270 40 12"><ofd:TextCode X="50" Y="280">价税合计(大写)</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="200 270 160 12"><ofd:TextCode X="200" Y="280">壹仟壹佰捌拾陆圆伍角整</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="50 290 40 12"><ofd:TextCode X="50" Y="300">备注:壹元优惠</ofd:TextCode></ofd:TextObject>
</ofd:Layer></ofd:Content></ofd:Page>
"""


@pytest.fixture
def ofd_sample_with_items(tmp_path) -> Path:
    """OFD 含 3 行明细(第 3 行为续行验证)+ 大写金额 + 备注干扰项。"""
    return _write_ofd(
        tmp_path,
        "with_items.ofd",
        OFD_XML,
        DOCUMENT_XML,
        {"Doc_0/Pages/Page_0/Content.xml": CONTENT_XML_WITH_ITEMS},
    )


# --- OFD 键名变体 + 全角冒号(#2 #3 回归) ---
OFD_XML_VARIANT_KEYS = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:OFD xmlns:ofd="http://www.ofdspec.org/2016" Version="1.2" DocType="OFD">
<ofd:DocBody><ofd:DocRoot>Doc_0/Document.xml</ofd:DocRoot>
<ofd:DocInfo><ofd:CustomDatas>
<ofd:CustomData Name="发票号码">99990000000000000010</ofd:CustomData>
<ofd:CustomData Name="合计(元)">3000.00</ofd:CustomData>
<ofd:CustomData Name="税额合计">390.00</ofd:CustomData>
<ofd:CustomData Name="价税合计(大写)">3390.00</ofd:CustomData>
<ofd:CustomData Name="开票时间">2026-07-01 09:00:00</ofd:CustomData>
</ofd:CustomDatas></ofd:DocInfo></ofd:DocBody></ofd:OFD>
"""

CONTENT_XML_FULLWIDTH_COLON = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:Page xmlns:ofd="http://www.ofdspec.org/2016"><ofd:Content><ofd:Layer Type="Body">
<ofd:TextObject Boundary="50 90 200 12"><ofd:TextCode X="50" Y="100">名称：全角销售方</ofd:TextCode></ofd:TextObject>
<ofd:TextObject Boundary="300 90 200 12"><ofd:TextCode X="300" Y="100">名称：全角购买方</ofd:TextCode></ofd:TextObject>
</ofd:Layer></ofd:Content></ofd:Page>
"""


@pytest.fixture
def ofd_sample_variant_keys(tmp_path) -> Path:
    """OFD 用键名变体(合计(元)/税额合计/价税合计(大写)/开票时间)+ 全角冒号。"""
    return _write_ofd(
        tmp_path,
        "variant.ofd",
        OFD_XML_VARIANT_KEYS,
        DOCUMENT_XML,
        {"Doc_0/Pages/Page_0/Content.xml": CONTENT_XML_FULLWIDTH_COLON},
    )


# --- OFD 多页(#7):Document.xml 声明两页,Content 分两个文件 ---
DOCUMENT_XML_MULTIPAGE = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:Document xmlns:ofd="http://www.ofdspec.org/2016">
<ofd:CommonData><ofd:PageArea><ofd:PhysicalBox>0 0 210 297</ofd:PhysicalBox></ofd:PageArea></ofd:CommonData>
<ofd:Pages>
<ofd:Page ID="1" BaseLoc="Pages/Page_0/Content.xml"/>
<ofd:Page ID="2" BaseLoc="Pages/Page_1/Content.xml"/>
</ofd:Pages></ofd:Document>
"""

CONTENT_XML_PAGE0 = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:Page xmlns:ofd="http://www.ofdspec.org/2016"><ofd:Content><ofd:Layer Type="Body">
<ofd:TextObject Boundary="50 90 200 12"><ofd:TextCode X="50" Y="100">名称:多页销售方</ofd:TextCode></ofd:TextObject>
</ofd:Layer></ofd:Content></ofd:Page>
"""

CONTENT_XML_PAGE1 = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:Page xmlns:ofd="http://www.ofdspec.org/2016"><ofd:Content><ofd:Layer Type="Body">
<ofd:TextObject Boundary="50 90 200 12"><ofd:TextCode X="50" Y="100">名称:多页购买方</ofd:TextCode></ofd:TextObject>
</ofd:Layer></ofd:Content></ofd:Page>
"""


@pytest.fixture
def ofd_sample_multipage(tmp_path) -> Path:
    """OFD 两页:Document.xml 声明 Page_0/Page_1,买卖方名称分在不同页。"""
    return _write_ofd(
        tmp_path,
        "multipage.ofd",
        OFD_XML,
        DOCUMENT_XML_MULTIPAGE,
        {
            "Doc_0/Pages/Page_0/Content.xml": CONTENT_XML_PAGE0,
            "Doc_0/Pages/Page_1/Content.xml": CONTENT_XML_PAGE1,
        },
    )


# --- OFD 错误路径:缺 OFD.xml / 非 ZIP ---
@pytest.fixture
def ofd_sample_missing_ofdxml(tmp_path) -> Path:
    """OFD 缺 OFD.xml(只有 Content),应报 UnsupportedFormatError。"""
    p = tmp_path / "no_ofdxml.ofd"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Doc_0/Pages/Page_0/Content.xml", CONTENT_XML)
    p.write_bytes(buf.getvalue())
    return p


@pytest.fixture
def ofd_sample_badzip(tmp_path) -> Path:
    """非 ZIP 的伪 OFD,应报 UnsupportedFormatError。"""
    p = tmp_path / "bad.ofd"
    p.write_bytes(b"not a zip file content")
    return p


# --- 虚构版式发票 PDF(reportlab 生成,模拟真实发票的绝对坐标文本排布) ---
@pytest.fixture
def pdf_sample(tmp_path) -> Path:
    """生成虚构版式发票 PDF,返回路径。注册 CJK 字体确保中文为真实文本(非 .notdef)。"""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))

    pdf_path = tmp_path / "sample_invoice.pdf"
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    c.setFont("STSong-Light", 10)
    _, h = A4
    y = h - 50
    c.drawString(200, y, "电子发票（增值税专用发票）")
    y -= 20
    c.drawString(300, y, "发票号码：")
    c.drawString(370, y, "99990000000000000003")
    c.drawString(300, y - 15, "开票日期：")
    c.drawString(370, y - 15, "2026年05月19日")
    y -= 50
    # 买卖方区
    c.drawString(50, y, "名称:测试销售方有限公司")
    c.drawString(300, y, "名称:测试购买方有限公司")
    y -= 15
    c.drawString(50, y, "统一社会信息代码/纳税人识别号:91SELLERTAXID00000X")
    c.drawString(300, y, "统一社会信息代码/纳税人识别号:91BUYERTAXID00000Y")
    y -= 40
    # 表头(8 列)
    c.drawString(50, y, "项目名称")
    c.drawString(200, y, "规格型号")
    c.drawString(260, y, "单位")
    c.drawString(300, y, "数量")
    c.drawString(340, y, "单价")
    c.drawString(390, y, "金额")
    c.drawString(440, y, "税率")
    c.drawString(480, y, "税额")
    y -= 20
    # 明细行 1(有规格)
    c.drawString(50, y, "*交通运输设备*测试品甲")
    c.drawString(200, y, "TEST-001")
    c.drawString(260, y, "根")
    c.drawString(300, y, "2")
    c.drawString(340, y, "500")
    c.drawString(390, y, "1000.00")
    c.drawString(440, y, "13%")
    c.drawString(480, y, "130.00")
    y -= 20
    # 明细行 2(规格为空 —— 验证空单元格不错位)
    c.drawString(50, y, "*交通运输设备*无规格品")
    c.drawString(260, y, "个")
    c.drawString(300, y, "3")
    c.drawString(340, y, "100")
    c.drawString(390, y, "300.00")
    c.drawString(440, y, "13%")
    c.drawString(480, y, "39.00")
    y -= 20
    # 明细行 3(凑够 3 行以触发列对齐 min_words_vertical=3)
    c.drawString(50, y, "*交通运输设备*丙品")
    c.drawString(200, y, "C-3")
    c.drawString(260, y, "件")
    c.drawString(300, y, "5")
    c.drawString(340, y, "10")
    c.drawString(390, y, "50.00")
    c.drawString(440, y, "13%")
    c.drawString(480, y, "6.50")
    y -= 20
    # 合计行(1000+300+50=1350 ; 130+39+6.5=175.5)
    c.drawString(50, y, "合计")
    c.drawString(390, y, "1350.00")
    c.drawString(480, y, "175.50")
    y -= 20
    c.drawString(50, y, "价税合计(大写)")
    c.drawString(200, y, "壹仟伍佰贰拾伍圆伍角整")
    c.drawString(390, y, "1525.50")
    c.save()
    return pdf_path


# --- 虚构 ZIP fixtures(模拟税务局完整下载:含 pdf+ofd+嵌套 zip) ---
_XML_FIXTURE = Path(__file__).parent / "fixtures" / "invoice" / "sample_einvoice.xml"


@pytest.fixture
def zip_with_xml(tmp_path) -> Path:
    """完整 ZIP:含 pdf+ofd 占位 + 嵌套 zip(内含 xml),模拟完整下载。应优先采信 xml。"""
    xml_src = _XML_FIXTURE.read_bytes()
    inner_buf = io.BytesIO()
    with zipfile.ZipFile(inner_buf, "w") as zf:
        zf.writestr("dzfp_99990000000000000001.xml", xml_src)
    inner_bytes = inner_buf.getvalue()

    outer_path = tmp_path / "full_invoice.zip"
    with zipfile.ZipFile(outer_path, "w") as zf:
        zf.writestr("some.pdf", b"%PDF-1.4 fake")
        zf.writestr("some.ofd", b"PK fake")
        zf.writestr("99990000000000000001.zip", inner_bytes)
    return outer_path


@pytest.fixture
def zip_xml_only(tmp_path) -> Path:
    """ZIP 内直接含 XML(无嵌套)。"""
    xml_src = _XML_FIXTURE.read_bytes()
    p = tmp_path / "xml_only.zip"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("dzfp_99990000000000000001.xml", xml_src)
    return p


@pytest.fixture
def zip_ofd_only(tmp_path, ofd_sample) -> Path:
    """ZIP 内只含 OFD(无 xml),应回退到 OFD。"""
    ofd_bytes = ofd_sample.read_bytes()
    p = tmp_path / "ofd_only.zip"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("some.ofd", ofd_bytes)
    return p


# --- 虚构 PNG 图片 fixture(Pillow 生成,纯色,供 pdf CLI/转换器端到端测试共享) ---
@pytest.fixture
def png_sample(tmp_path) -> Path:
    """生成一个纯色 PNG(10x10 RGB)。Pillow 是运行时依赖,Linux CI 已装,不走 COM。"""
    from PIL import Image

    p = tmp_path / "sample.png"
    Image.new("RGB", (10, 10), (255, 0, 0)).save(str(p))
    return p


# --- 虚构 Excel 工厂 fixture(openpyxl 生成,供 excel merge 的 core/CLI/GUI/worker 测试共享) ---
@pytest.fixture
def make_xlsx(tmp_path):
    """工厂 fixture:make_xlsx(名称, {工作表名: 行数据}) -> Path,生成虚构 xlsx。

    extra_sheets 参数可传 {工作表名: sheet_state} 额外建空表(如 hidden)。
    """

    def _make(
        name: str,
        sheets: dict[str, list[list[object]]],
        extra_sheets: dict[str, str] | None = None,
    ) -> Path:
        from openpyxl import Workbook

        wb = Workbook()
        wb.remove(wb.active)
        for title, rows in sheets.items():
            ws = wb.create_sheet(title)
            for row in rows:
                ws.append(row)
        for title, state in (extra_sheets or {}).items():
            wb.create_sheet(title).sheet_state = state
        path = tmp_path / name
        wb.save(path)
        return path

    return _make


# --- 虚构 PDF fixture:模拟真实发票形态(拆字表头+长单价+购/销标签) ---
@pytest.fixture
def pdf_sample_realistic(tmp_path) -> Path:
    """模拟真实发票版式的 PDF。

    关键特征(对应 pdf_parser 重构解决的根因):
    - 拆字表头:'单'+'位'/'数'+'量' 等独立 word(真实发票形态,非连写)
    - 长单价: 96.2001361061947(验证 word 中心判列,不误归数量)
    - 购/销竖排标签 + 名称分区(验证按标签 x 定位买卖方)
    - 跨行价税合计(大写标签行与金额行分离)
    - 商品名跨 2 行(名称主体 + 续行'块(L135)')
    """
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))

    pdf_path = tmp_path / "realistic_invoice.pdf"
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    c.setFont("STSong-Light", 10)
    _, h = A4

    # 标题 + 号码
    c.drawString(200, h - 40, "电子发票（增值税专用发票）")
    c.drawString(400, h - 40, "发票号码：")
    c.drawString(470, h - 40, "99990000000000000099")
    c.drawString(400, h - 55, "开票日期：")
    c.drawString(470, h - 55, "2026年07月09日")

    # 购/销竖排标签(真实发票左侧"购买方"、右侧"销售方")
    left_x, right_x = 16, 300
    for i, ch in enumerate("购买方信息"):
        c.drawString(left_x, h - 80 - i * 12, ch)
    for i, ch in enumerate("销售方信息"):
        c.drawString(right_x, h - 80 - i * 12, ch)
    # 名称(左=购买方,右=销售方)——与真实发票一致
    c.drawString(30, h - 84, "名称:徐州中车轨道装备有限公司")
    c.drawString(315, h - 84, "名称:中车南京浦镇车辆有限公司")
    # 税号(带"统一社会信用代码/"前缀,验证裁剪)
    c.drawString(30, h - 110, "统一社会信用代码/纳税人识别号:91BUYERTAXID00000Z")
    c.drawString(315, h - 110, "统一社会信用代码/纳税人识别号:91SELLERTAXID00000X")

    # 拆字表头(真实发票形态:单字独立 word)
    hy = h - 140
    c.drawString(47, hy, "项目名称")
    c.drawString(117, hy, "规格型号")
    c.drawString(189, hy, "单")
    c.drawString(207, hy, "位")
    c.drawString(263, hy, "数")
    c.drawString(281, hy, "量")
    c.drawString(334, hy, "单")
    c.drawString(352, hy, "价")
    c.drawString(408, hy, "金")
    c.drawString(426, hy, "额")
    c.drawString(445, hy, "税率/征收率")
    c.drawString(549, hy, "税")
    c.drawString(567, hy, "额")

    # 明细行 1(跨 2 行:名称主体 + 续行)
    y1 = hy - 20
    c.drawString(12, y1, "*交通运输设备*补强")
    c.drawString(117, y1, "P000002356623")
    c.drawString(198, y1, "件")
    c.drawString(278, y1, "26")
    c.drawString(290, y1, "96.2001361061947")  # 长单价,x0 紧贴数量
    c.drawString(403, y1, "2501.20")
    c.drawString(463, y1, "13%")
    c.drawString(555, y1, "325.16")
    # 续行:仅名称列
    y2 = y1 - 12
    c.drawString(12, y2, "块（L")
    c.drawString(39, y2, "135）")

    # 合计行(两字分离 '合'+'计' + ¥ 符号)
    y3 = y2 - 16
    c.drawString(69, y3, "合")
    c.drawString(114, y3, "计")
    c.drawString(392, y3, "¥2501.20")
    c.drawString(543, y3, "¥325.16")

    # 价税合计行(大写标签行 与 金额行 跨行)
    y4 = y3 - 16
    c.drawString(55, y4, "价税合计(大写)")
    c.drawString(182, y4, "贰仟捌佰贰拾陆圆叁角陆分")
    c.drawString(407, y4, "(小写)")
    # 金额在相邻 y 行(真实发票如此)
    y5 = y4 - 3
    c.drawString(443, y5, "¥2826.36")

    c.save()
    return pdf_path


@pytest.fixture
def make_text_pdf(tmp_path):
    """工厂:make_text_pdf(名称, [每页文字]) -> Path,生成每页一段文字的 PDF。

    reportlab 逐页 drawString,pypdf extract_text 可逐页取回文字,
    供 pdf_sort 的匹配/排序测试使用。默认 Helvetica 仅支持 ASCII 文字;
    中文标签的匹配容错用纯字符串在 core/pdf_sort/keys 单测覆盖。
    """

    def _make(name: str, page_texts: list[str]) -> Path:
        from reportlab.pdfgen import canvas

        pdf_path = tmp_path / name
        c = canvas.Canvas(str(pdf_path), pagesize=(612, 792))
        for text in page_texts:
            c.drawString(72, 700, text)
            c.showPage()
        c.save()
        return pdf_path

    return _make


@pytest.fixture
def pdf_conversion(make_text_pdf):
    """模拟按路径导出的转换器，成功时实际关闭并交付一份可读取的 PDF。"""

    def convert(source, output, *args, **kwargs):
        make_text_pdf(str(output.absolute()), ["sample"])
        return True, ""

    return convert


@pytest.fixture
def store_lock_probe(monkeypatch):
    """观察真实线程锁拒绝即时获取,不用 sleep 猜测竞争者是否已经执行。"""
    from file_toolbox.common import store_lock

    contended = threading.Event()
    progressed = threading.Event()
    original = store_lock._thread_lock_for

    class ObservedLock:
        def __init__(self, lock):
            self.lock = lock

        def acquire(self, *, timeout):
            if self.lock.acquire(blocking=False):
                return True
            contended.set()
            progressed.set()
            return self.lock.acquire(timeout=timeout)

        def release(self):
            self.lock.release()

    monkeypatch.setattr(store_lock, "_thread_lock_for", lambda key: ObservedLock(original(key)))
    return contended, progressed
