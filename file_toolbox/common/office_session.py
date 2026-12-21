"""COM 线程配对与 Office 任务资源边界。

Word/Excel 的独立实例已经过真实 Windows 验证。PowerPoint 是 MultiUse，
WPS 的隔离能力不作假设：借用其应用时不修改全局属性，也不调用 Quit。
专属与借用按 ProgID 实际绑定的 COM 类判定，不按 ProgID 名字：WPS 兼容模式会把
Word/Excel.Application 改绑到 WPS 自己的服务器。
文档仅接管本次 Open 返回且此前未打开的目标；所有调用仍是协作式、可能阻塞。
"""

from __future__ import annotations

import contextlib
import gc
import os
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Literal, cast

# Microsoft SingleUse 应用；不要把 DispatchEx 等同于所有引擎都独占进程。
_OWNED_APPLICATIONS = {"Word.Application": "Documents", "Excel.Application": "Workbooks"}
# 微软应用服务器的固定 CLSID(各版本 Office 一致)。ProgID 名不能证明归属:WPS
# 「兼容第三方系统和软件」会把 Word/Excel/PowerPoint.Application 改绑到 WPS 自己的
# COM 类,此后 Dispatch 这些 ProgID 得到的是 WPS 会话。
_MICROSOFT_APPLICATION_CLSIDS = {
    "Word.Application": "{000209ff-0000-0000-c000-000000000046}",
    "Excel.Application": "{00024500-0000-0000-c000-000000000046}",
    "PowerPoint.Application": "{91493441-5a91-11cf-8700-00aa0060263b}",
}
DocumentCollection = Literal["Documents", "Workbooks", "Presentations"]


def _initialize_com() -> None:
    # pywin32 的主初始化线程不累计嵌套计数；直接调用系统 API 才能成对释放。
    import ctypes

    import pythoncom

    ole32 = ctypes.OleDLL("ole32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    ole32.CoInitializeEx(None, pythoncom.COINIT_APARTMENTTHREADED)


def _uninitialize_com() -> None:
    import ctypes

    ole32 = ctypes.WinDLL("ole32")
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoUninitialize()


class ComSession:
    """在同一线程配对 CoInitialize/CoUninitialize；无 pywin32 时不初始化。"""

    def __init__(self) -> None:
        self._inited = False
        self._thread_id: int | None = None

    def __enter__(self) -> ComSession:
        if self._inited:
            raise RuntimeError("COM 会话不能重复进入")
        try:
            _initialize_com()
        except ImportError:
            return self
        self._inited = True
        self._thread_id = threading.get_ident()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._inited:
            if self._thread_id != threading.get_ident():
                raise RuntimeError("COM 会话必须在初始化线程释放")
            try:
                _uninitialize_com()
            finally:
                self._inited = False
                self._thread_id = None


def retry_com_call[T](
    operation: Callable[[], T], cancel_check: Callable[[], bool] | None = None
) -> T:
    """仅恢复被 COM 明确拒绝的单次调用；不重放事务，也不能中断阻塞调用。"""
    deadline = time.monotonic() + 5.0
    while True:
        if cancel_check is not None and cancel_check():
            raise InterruptedError("操作已取消")
        try:
            return operation()
        except Exception as error:
            try:
                import pywintypes
            except ImportError:
                raise error from None
            # RPC_E_CALL_REJECTED / RPC_E_SERVERCALL_RETRYLATER 均表示未执行调用。
            if (
                not isinstance(error, pywintypes.com_error)
                or not error.args
                or error.args[0]
                not in {
                    -2147418111,
                    -2147417846,
                }
            ):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(0.1, remaining))


def _hkcr_default_value(subkey: str) -> str | None:
    """HKCR 下 subkey 的默认值(去空白、小写)；非 Windows、键或默认值不存在返回 None。

    其它读取失败(如权限 OSError)向上抛出:那是"检测错误",不是"不存在"。
    """
    try:
        import winreg
    except ImportError:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, subkey) as key:
            value, _kind = winreg.QueryValueEx(key, "")
    except FileNotFoundError:
        return None
    normalized = value.strip().lower() if isinstance(value, str) else ""
    return normalized or None


def prog_id_clsid(prog_id: str) -> str | None:
    """ProgID 当前绑定的 COM 类(CLSID,小写)；绑定确认不存在返回 None。

    按 COM 解析 ProgID 的顺序只读注册表:先 ``ProgID\\CLSID``,没有时经
    ``ProgID\\CurVer`` 找带版本的 ProgID 再取其 CLSID。不触发 Dispatch。
    读取失败(权限等 OSError)向上抛出,调用方决定算"检测错误"还是"不算微软"。
    """
    clsid = _hkcr_default_value(rf"{prog_id}\CLSID")
    if clsid is not None:
        return clsid
    versioned = _hkcr_default_value(rf"{prog_id}\CurVer")
    if versioned is None:
        return None
    return _hkcr_default_value(rf"{versioned}\CLSID")


def probe_microsoft_application_binding(prog_id: str) -> bool:
    """探测微软 ProgID 是否仍绑定微软自己的应用服务器；非微软 ProgID 恒为 False。

    绑定到别的服务器、或绑定确认不存在 → False;读取失败(权限等 OSError)向上
    抛出,供需要区分"检测错误"与"未安装"的三态预筛使用。
    """
    expected = _MICROSOFT_APPLICATION_CLSIDS.get(prog_id)
    return expected is not None and prog_id_clsid(prog_id) == expected


def is_microsoft_application_prog_id(prog_id: str) -> bool:
    """ProgID 当前是否仍绑定微软自己的应用服务器；读取失败同样不算微软。

    供会话归属、证据登记这类"没有证据就不当微软"的调用方使用;要保留检测错误
    的预筛改用 probe_microsoft_application_binding。
    """
    try:
        return probe_microsoft_application_binding(prog_id)
    except OSError:
        return False


def shares_com_class(first: str, second: str) -> bool:
    """两个 ProgID 当前是否绑定同一个 COM 类；读不到或读取失败即 False。"""
    try:
        bound = prog_id_clsid(first)
        return bound is not None and bound == prog_id_clsid(second)
    except OSError:
        return False


def _owned_collection(prog_id: str) -> str | None:
    """专属应用的集合名:只有仍绑定微软服务器的 Word/Excel 才独占进程。"""
    if not is_microsoft_application_prog_id(prog_id):
        return None
    return _OWNED_APPLICATIONS.get(prog_id)


def disable_screen_updating(app: Any, prog_id: str) -> None:
    """批量处理期间关闭专属应用的屏幕刷新(业务提速)；借用的应用不改。

    专属应用收尾即 Quit,无需恢复。借用的会话(被 WPS 接管的 ProgID、WPS 自己的
    ProgID 等)会留给用户继续使用,关掉刷新后它不再重绘。
    """
    if _owned_collection(prog_id) is not None:
        app.ScreenUpdating = False


def init_office_app(prog_id: str) -> Any:
    """按需创建 COM 引用；专属应用才设置 Visible/DisplayAlerts。"""
    import win32com.client

    dispatch_ex = cast(Callable[[str], Any], win32com.client.DispatchEx)
    app = dispatch_ex(prog_id)
    if _owned_collection(prog_id) is not None:
        try:
            retry_com_call(lambda: setattr(app, "Visible", False))
            retry_com_call(lambda: setattr(app, "DisplayAlerts", False))
        except Exception:
            # 初始化属性失败也必须释放已创建的专属空应用。
            with contextlib.suppress(Exception):
                dispose_office_app(app, prog_id, raise_on_error=True)
            raise
    return app


def init_isolated_office_app(prog_id: str) -> Any:
    """只允许已验证独立实例语义的 Microsoft Word/Excel。"""
    if prog_id not in _OWNED_APPLICATIONS:
        raise ValueError(f"未验证该应用可创建独占会话: {prog_id}")
    try:
        genuine = probe_microsoft_application_binding(prog_id)
    except OSError as error:
        raise ValueError(
            f"未验证该应用可创建独占会话: 读取 {prog_id} 的 COM 类绑定失败({error})"
        ) from error
    if not genuine:
        raise ValueError(
            f"未验证该应用可创建独占会话: {prog_id} 当前未绑定 Microsoft Office 应用服务器"
            "(可能已被 WPS「兼容第三方系统和软件」接管)"
        )
    return init_office_app(prog_id)


def open_office_document(
    app: Any,
    collection_name: DocumentCollection,
    path: Path,
    *args: object,
    **kwargs: object,
) -> Any:
    """拒绝接管应用中已经打开的目标文档，避免稍后 Close 非任务文档。"""
    documents = getattr(app, collection_name)
    target = os.path.normcase(os.path.realpath(path))
    for document in documents:
        if os.path.normcase(os.path.realpath(document.FullName)) == target:
            raise RuntimeError(f"目标文档已在 Office 中打开，不能接管: {path.name}")
    return documents.Open(str(path.absolute()), *args, **kwargs)


@contextlib.contextmanager
def office_document(
    app: Any,
    collection_name: DocumentCollection,
    path: Path,
    *args: object,
    **kwargs: object,
) -> Iterator[Any]:
    """无论转换成功或失败都关闭本次文档；保留处理及关闭错误。"""
    document = open_office_document(app, collection_name, path, *args, **kwargs)

    def close() -> None:
        if collection_name == "Presentations":
            document.Saved = True  # 只丢弃本次转换的内存排版，不改原文件。
            document.Close()
        else:
            document.Close(False)

    try:
        yield document
    except Exception as error:
        try:
            close()
        except Exception as cleanup_error:
            raise RuntimeError(f"{error}；关闭 Office 文档失败: {cleanup_error}") from error
        raise
    else:
        close()


def dispose_office_app(
    app: Any | None,
    prog_id: str,
    *,
    gc_pause: float = 0.0,
    raise_on_error: bool = False,
) -> None:
    """仅 Quit 已知专属且没有未关闭文档的应用；共享引用只由调用方释放。

    不按进程名/PID 差集清理，也不能硬中断正在进行的 COM 调用。
    调用方必须在创建线程关闭文档、清空引用，再退出 ComSession。
    """
    if app is None:
        return
    # 先回收文档代理的循环引用，避免 Quit 后等待 GC 时 Word 已退出。
    gc.collect()
    quit_error: Exception | None = None
    try:
        collection_name = _owned_collection(prog_id)
        if collection_name is not None:
            count = retry_com_call(lambda: getattr(app, collection_name).Count)
            if count != 0:
                identity = prog_id
                # PID 仅用于人工定位保留的会话，绝不作为 kill/归属授权。
                with contextlib.suppress(Exception):
                    import win32gui
                    import win32process

                    window = app.ActiveWindow if prog_id == "Word.Application" else app
                    hwnd = window.Hwnd
                    if win32gui.IsWindow(hwnd):
                        thread_id, pid = win32process.GetWindowThreadProcessId(hwnd)
                        if thread_id and pid:
                            identity += f" (PID {pid})"
                raise RuntimeError(
                    f"{identity} 仍有 {count} 个未关闭文档，保留会话，不执行 Quit；"
                    "请在该应用中保存并关闭文档"
                )
            retry_com_call(lambda: app.Quit())
            # pywin32 动态代理先保存 IDispatch，后保存 ITypeInfo/ITypeComp。
            # 默认析构顺序可能先断开 Office，余下类型接口再释放会触发 RPC 异常。
            # Quit 成功后只清本地类型缓存，主接口仍由调用方按原生命周期释放。
            state = getattr(app, "__dict__", None)
            if isinstance(state, dict) and "_oleobj_" in state and "_lazydata_" in state:
                state["_lazydata_"] = None
    except Exception as error:
        quit_error = error
    if gc_pause > 0:
        time.sleep(gc_pause)
    if quit_error is not None and raise_on_error:
        raise RuntimeError(f"关闭 Office 应用失败: {quit_error}") from quit_error
