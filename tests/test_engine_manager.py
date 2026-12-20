"""EngineManager 注册表探测/证据喂养/single-flight 单元测试。

不触发真实 COM Dispatch,仅用 monkeypatch 替换 winreg/DispatchEx/engine_cache。
winreg 相关用例直接用真实模块对象做 monkeypatch,故仅在 Windows(winreg 存在)
上有效;非 Windows 跳过(产品本身的 _probe_registry 已对 ImportError 做了回退
处理)。
"""

import threading
import time
from unittest.mock import MagicMock

import pytest

from file_toolbox.core.batch_pdf import engine_cache
from file_toolbox.core.batch_pdf.engine_manager import (
    EngineManager,
    _engine_suite_for_prog_id,
    _probe_registry_outcome,
)


@pytest.fixture(autouse=True)
def _reset_engine_manager_class_state():
    """每用例前后重置 EngineManager 类级状态(缓存/缓存来源/飞行订阅者)。

    memo 与 single-flight 订阅者是类级共享状态,任一用例遗留都会改变后续用例的
    探测/投递路径;原先各用例手写的尾部清理只覆盖 _cached_engines 一项。
    按 kind 的预筛 memo 与 verified 证据同样是类级共享(经真实 init_* 的用例
    会写入,如 WPS 回退成功),一并复位,避免跨文件污染能力展示用例。
    """
    EngineManager._cached_engines = None
    EngineManager._cache_source = None
    EngineManager._flight_subscribers = None
    EngineManager._cached_kind_probes = None
    EngineManager._verified_kinds = {}
    yield
    EngineManager._cached_engines = None
    EngineManager._cache_source = None
    EngineManager._flight_subscribers = None
    EngineManager._cached_kind_probes = None
    EngineManager._verified_kinds = {}


@pytest.fixture
def engine_cache_stub(monkeypatch):
    """隔离持久引擎缓存:load/load_with_reason 可编程返回,save 只记录不落盘。

    没有此 stub 时证据喂养与缓存来源回显会真读写 cwd 下
    .file_toolbox/settings.json(含事务锁 sidecar 文件),既污染仓库工作树,
    也让断言依赖文件系统。
    """
    state = {"load": None, "reason": "missing", "saved": []}
    monkeypatch.setattr(engine_cache, "load", lambda *a, **k: state["load"])
    monkeypatch.setattr(
        engine_cache, "load_with_reason", lambda *a, **k: (state["load"], state["reason"])
    )
    monkeypatch.setattr(
        engine_cache, "save", lambda engines, *a, **k: state["saved"].append(dict(engines)) or True
    )
    return state


def test_record_kind_success_validates_and_marks():
    """P5:非 PDF 适配器的证据登记入口——非法 kind/engine fail closed,
    合法登记写入同一 verified 存储(不新建缓存)。"""
    with pytest.raises(ValueError, match="未知的 Office 应用类别"):
        EngineManager.record_kind_success("wordx")
    with pytest.raises(ValueError, match="未知的引擎套件"):
        EngineManager.record_kind_success("word", "kingsoft")
    EngineManager.record_kind_success("excel", "office")
    assert EngineManager._verified_kinds == {"excel": "office"}


def test_probe_registry_returns_true_when_key_exists(monkeypatch):
    """HKCR 下存在 ProgID → 返回 True。"""
    winreg = pytest.importorskip("winreg")

    def fake_open_key(root, subkey, *args, **kwargs):
        if subkey.lower() == "word.application":
            return object()  # 假的 key handle
        raise FileNotFoundError(subkey)

    monkeypatch.setattr(winreg, "OpenKey", fake_open_key)
    monkeypatch.setattr(winreg, "CloseKey", lambda h: None)

    assert EngineManager._probe_registry("Word.Application") is True
    assert EngineManager._probe_registry("KWPS.Application") is False


def test_probe_registry_returns_false_on_file_not_found(monkeypatch):
    winreg = pytest.importorskip("winreg")

    def raise_fnf(root, subkey, *args, **kwargs):
        raise FileNotFoundError(subkey)

    monkeypatch.setattr(winreg, "OpenKey", raise_fnf)
    monkeypatch.setattr(winreg, "CloseKey", lambda h: None)

    assert EngineManager._probe_registry("Word.Application") is False


def test_probe_registry_returns_false_on_os_error(monkeypatch):
    """权限错误等 OSError 也视为不可用。"""
    winreg = pytest.importorskip("winreg")

    def raise_os(root, subkey, *args, **kwargs):
        raise OSError("denied")

    monkeypatch.setattr(winreg, "OpenKey", raise_os)
    monkeypatch.setattr(winreg, "CloseKey", lambda h: None)

    assert EngineManager._probe_registry("Word.Application") is False


def test_detect_uses_registry_by_default(monkeypatch):
    """force_refresh=False(默认)走注册表,不调 _try_detect。"""
    # 清缓存避免串测
    EngineManager._cached_engines = None
    em = EngineManager()

    calls = []
    monkeypatch.setattr(
        EngineManager, "_probe_registry", lambda prog_id: calls.append(prog_id) or True
    )
    monkeypatch.setattr(
        EngineManager, "_try_detect", lambda *a, **k: pytest.fail("不应调用真 Dispatch")
    )

    result = em._detect_available_engines(force_refresh=False)
    assert result == {"office": True, "wps": True}
    assert "Word.Application" in calls
    assert "KWPS.Application" in calls


def test_detect_force_refresh_uses_real_dispatch(monkeypatch):
    """force_refresh=True 走 _try_detect(真 Dispatch),不调注册表。"""
    EngineManager._cached_engines = None
    em = EngineManager()

    monkeypatch.setattr(
        EngineManager, "_probe_registry", lambda *a, **k: pytest.fail("force_refresh 不应走注册表")
    )
    monkeypatch.setattr(EngineManager, "_try_detect", lambda *a, **k: True)

    result = em._detect_available_engines(force_refresh=True)
    assert result == {"office": True, "wps": True}


# ---------------------------------------------------------------------------
# 转换期证据喂养(record_engine_evidence):预检兑现(ensure_verified)已删除,
# 真实 Dispatch 成功即证据,精确更新缓存;临时失败不写死 False、不落盘。
# ---------------------------------------------------------------------------


def test_conversion_success_feeds_engine_evidence(monkeypatch, engine_cache_stub):
    """转换成功即喂养:Dispatch Word.Application 成功 → office=True 精确落盘。

    落盘记录的另一键保留既有持久值(wps=False),不被注册表预筛值(wps=True)
    覆盖——证据只精确更新对应引擎键,不污染整份缓存。
    """
    EngineManager._cached_engines = None
    # 注册表预筛:office 未注册、wps 注册(record_engine_evidence 补筛会用到)
    monkeypatch.setattr(
        EngineManager, "_probe_registry", lambda prog_id: prog_id == "KWPS.Application"
    )
    engine_cache_stub["load"] = {"office": False, "wps": False}  # 既有持久记录
    em = EngineManager()

    app = MagicMock()
    dispatch = _stub_dispatch(monkeypatch, return_value=app)

    # auto 引擎:预筛 wps-only → 目标 KWPS,但回退顺序首个 Word.Application 成功
    assert em.init_word() is app

    assert EngineManager._cached_engines["office"] is True
    assert engine_cache_stub["saved"] == [{"office": True, "wps": False}]
    assert dispatch.call_count == 1


def test_conversion_evidence_other_key_falls_back_to_cache(monkeypatch, engine_cache_stub):
    """无既有持久记录时,落盘另一键取当前进程内缓存(注册表预筛)值。"""
    EngineManager._cached_engines = None
    monkeypatch.setattr(
        EngineManager, "_probe_registry", lambda prog_id: prog_id == "KWPS.Application"
    )
    em = EngineManager()
    _stub_dispatch(monkeypatch, return_value=MagicMock())

    assert em.init_word() is not None

    # 预筛 {office:False,wps:True} + office 证据 → {office:True,wps:True}
    assert engine_cache_stub["saved"] == [{"office": True, "wps": True}]


def test_transient_dispatch_failure_keeps_registry_verdict(monkeypatch, engine_cache_stub):
    """临时 Dispatch 失败不得写死 False:registry office=True + 首个 ProgID 失败 →
    缓存 office 保持 True、save 未以 office=False 落盘、回退循环仍尝试第二 ProgID。

    旧实现(ensure_verified 把临时 Dispatch 失败写成 False 并落盘 7 天)此测试必红。
    """
    EngineManager._cached_engines = {"office": True, "wps": True}
    em = EngineManager()

    wps_app = MagicMock()
    dispatch = _stub_dispatch(monkeypatch, side_effect=[RuntimeError("office busy"), wps_app])

    assert em.init_word() is wps_app  # 首个 ProgID(Word)失败 → 回退 KWPS 成功
    assert dispatch.call_count == 2

    # office 键保持注册表结论 True;落盘记录里 office 恒为 True(只追加 wps 证据)
    assert EngineManager._cached_engines["office"] is True
    assert engine_cache_stub["saved"] == [{"office": True, "wps": True}]


def test_record_engine_evidence_false_is_warning_only(engine_cache_stub, caplog):
    """record_engine_evidence(engine, False):不改缓存、不落盘,只记 warning。"""
    EngineManager._cached_engines = {"office": True, "wps": False}
    em = EngineManager()

    with caplog.at_level("WARNING"):
        em.record_engine_evidence("office", False)

    assert EngineManager._cached_engines == {"office": True, "wps": False}  # 不改缓存
    assert engine_cache_stub["saved"] == []  # 不落盘
    assert any("office" in record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# 检测终态契约、缓存来源回显(AC2)、single-flight 并发合并(AC5)、memo 快速路径
# ---------------------------------------------------------------------------


def test_detect_persists_no_engine_conclusion(monkeypatch, engine_cache_stub):
    """注册表判定双无 → 检测完成落盘 {False,False}(AC2:无 Office 也有可缓存结论)。"""
    EngineManager._cached_engines = None
    em = EngineManager()
    monkeypatch.setattr(EngineManager, "_probe_registry", lambda prog_id: False)

    received: list[str] = []
    em._async_detect_body(callback=received.append)

    assert engine_cache_stub["saved"] == [{"office": False, "wps": False}]
    assert received == ["未检测到Office软件"]  # missing 来源 → 无后缀


def test_engine_info_appends_suffix_on_cache_hit(monkeypatch, engine_cache_stub):
    """持久记录与检测结果一致(hit)→ 文案含"（缓存已验证）"后缀。"""
    EngineManager._cached_engines = None
    em = EngineManager()
    monkeypatch.setattr(
        EngineManager, "_probe_registry", lambda prog_id: prog_id == "Word.Application"
    )
    engine_cache_stub["load"] = {"office": True, "wps": False}
    engine_cache_stub["reason"] = "hit"

    received: list[str] = []
    em._async_detect_body(callback=received.append)

    assert "MS Office" in received[0]
    assert "（缓存已验证）" in received[0]


def test_engine_info_no_suffix_on_mismatch_or_missing(monkeypatch, engine_cache_stub):
    """持久记录缺失(missing)或与检测结果不一致(mismatch)→ 文案无后缀。"""
    EngineManager._cached_engines = None
    em = EngineManager()
    monkeypatch.setattr(
        EngineManager, "_probe_registry", lambda prog_id: prog_id == "Word.Application"
    )

    received: list[str] = []
    em._async_detect_body(callback=received.append)
    assert "（缓存已验证）" not in received[0]  # missing

    # mismatch:有有效持久记录,但与本次注册表检测结果不一致(安装发生变化)
    EngineManager._cached_engines = None
    engine_cache_stub["load"] = {"office": False, "wps": False}
    engine_cache_stub["reason"] = "hit"
    received.clear()
    em._async_detect_body(callback=received.append)
    assert "（缓存已验证）" not in received[0]


def test_async_detect_body_reports_failure_as_terminal_state(monkeypatch):
    """探测抛异常 → callback 恰好收到一次"引擎检测失败: ..."终态文案。

    旧实现 except 只记 warning 不回调(页面停在"正在检测"收不到终态),此测试必红。
    """

    def raise_boom(**kwargs):
        raise RuntimeError("boom")

    em = EngineManager()
    monkeypatch.setattr(em, "_detect_available_engines", raise_boom)

    received: list[str] = []
    result = em._async_detect_body(callback=received.append)

    assert received == ["引擎检测失败: boom"]
    assert result == "引擎检测失败: boom"


def test_detect_engines_async_single_flight_merges_concurrent_requests(
    monkeypatch, engine_cache_stub
):
    """single-flight:并发两次 detect_engines_async 只探测一次,两订阅者同获结果。

    旧实现(每请求各开 daemon 线程、各自探测)此测试必红:探测会发生两次。
    回调在锁外执行:回调内能立即获取飞行锁即证明投递未持锁(GUI 不等锁)。
    """
    EngineManager._cached_engines = None
    probe_started = threading.Event()
    release_probe = threading.Event()
    probe_calls: list[bool] = []

    def blocking_detect(self, force_refresh=False):
        probe_calls.append(force_refresh)
        probe_started.set()
        assert release_probe.wait(timeout=5), "探测阻塞超过 5s,测试自身失败"
        return {"office": True, "wps": False}

    monkeypatch.setattr(EngineManager, "_detect_available_engines", blocking_detect)

    lock_free_during_callback: list[bool] = []
    results: list[str] = []

    def subscriber(info: str) -> None:
        # 回调在锁外:能立即拿到飞行锁说明投递时未持锁
        if EngineManager._flight_lock.acquire(timeout=2):
            EngineManager._flight_lock.release()
            lock_free_during_callback.append(True)
        results.append(info)

    em = EngineManager()
    em.detect_engines_async(callback=subscriber)
    assert probe_started.wait(timeout=5)  # 首个 flight 的探测已进入阻塞点
    em.detect_engines_async(callback=subscriber)  # 并发第二订阅 → 合并进同一 flight

    release_probe.set()

    deadline = time.time() + 5
    while len(results) < 2 and time.time() < deadline:
        time.sleep(0.01)
    assert probe_calls == [False]  # 恰好一次探测,且为注册表路径(force_refresh=False)
    assert len(results) == 2 and results[0] is results[1]  # 同一结果对象广播
    assert lock_free_during_callback == [True, True]


def test_serve_flight_isolates_failing_subscriber(monkeypatch):
    """_serve_flight:结果广播在锁外;单个订阅者抛异常不影响其余订阅者收到结果。"""
    em = EngineManager()
    monkeypatch.setattr(EngineManager, "_async_detect_body", lambda self, callback=None: "探测文案")

    def bad_subscriber(info: str) -> None:
        raise RuntimeError("subscriber boom")

    received: list[str] = []
    with EngineManager._flight_lock:
        EngineManager._flight_subscribers = [bad_subscriber, received.append]

    em._serve_flight()

    assert received == ["探测文案"]
    assert EngineManager._flight_subscribers is None  # 飞行已解除


def test_async_detect_body_memo_fast_path(monkeypatch, engine_cache_stub):
    """memo 快速路径:_cached_engines 已填充 → 再次检测直接返回,不重复探测注册表。"""
    EngineManager._cached_engines = None
    em = EngineManager()
    probed: list[str] = []
    monkeypatch.setattr(
        EngineManager, "_probe_registry", lambda prog_id: probed.append(prog_id) or True
    )

    em._async_detect_body()
    assert len(probed) == 2  # 首次探测 Word + KWPS
    em._async_detect_body()
    assert len(probed) == 2  # memo 命中,未重探注册表


def test_async_detect_body_uses_registry_probe_not_dispatch(monkeypatch, engine_cache_stub):
    """回归:启动异步检测必须走注册表(force_refresh=False),不应触发真 Dispatch。

    此前 detect_engines_async 的 worker 以 force_refresh=True 调用,每次打开对话框都
    Dispatch Word/WPS,违背注册表快速探测的设计目标。worker 体已抽到
    _async_detect_body,可直接同步断言。
    适配说明(Issue #123):检测体新增缓存来源回显,故补 engine_cache_stub 隔离
    持久缓存读写。
    """
    EngineManager._cached_engines = None  # 清缓存避免直接命中
    em = EngineManager()

    detect_calls = []
    try_calls = []

    def _spy_detect(self, force_refresh=False):
        detect_calls.append(force_refresh)
        return {"office": True, "wps": False}

    monkeypatch.setattr(EngineManager, "_detect_available_engines", _spy_detect)
    monkeypatch.setattr(
        EngineManager,
        "_try_detect",
        lambda *a, **k: try_calls.append(a) or pytest.fail("启动检测不应走真 Dispatch"),
    )

    # 回调应被调用,参数为 get_engine_info(use_cache=True) 的返回字符串
    captured = {}
    em._async_detect_body(callback=lambda info: captured.setdefault("info", info))

    assert len(detect_calls) == 1
    assert detect_calls[0] is False  # 关键:force_refresh=False(注册表探测)
    assert try_calls == []  # 未触发真 Dispatch
    assert "info" in captured and isinstance(captured["info"], str)


# ---------------------------------------------------------------------------
# 补充覆盖:_probe_registry ImportError 分支、缓存命中、get_engine_info 各分支、
# _get_prog_id auto 选择、_prog_ids_to_try、init_* 非 win32 抛错、_async_detect_body except。
# 均纯逻辑/mock,不触发真实 COM。
# ---------------------------------------------------------------------------


def test_probe_registry_import_error_returns_false(monkeypatch):
    """winreg import 失败(非 win32)→ 返回 False。

    覆盖 engine_manager.py 行 100-101。通过让内置 __import__ 对 winreg 抛 ImportError
    模拟非 Windows 环境(Linux CI 上 winreg 本就不存在,但确保该分支被显式覆盖)。
    """
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "winreg":
            raise ImportError("simulated non-windows")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert EngineManager._probe_registry("Word.Application") is False


def test_detect_returns_cache_when_present():
    """已缓存且非 force_refresh → 直接返回缓存,不重新探测。

    覆盖 engine_manager.py 行 115-116。
    """
    cached = {"office": True, "wps": False}
    EngineManager._cached_engines = cached
    em = EngineManager()
    assert em._detect_available_engines() is cached
    # 清理,避免污染后续测试
    EngineManager._cached_engines = None


def test_get_engine_info_both_engines():
    """office + wps 都可用 → 信息含两者。

    覆盖 engine_manager.py 行 148-151, 156。
    """
    EngineManager._cached_engines = {"office": True, "wps": True}
    em = EngineManager()
    info = em.get_engine_info()
    assert "MS Office" in info
    assert "WPS" in info
    # 转换由应用自身的 ExportAsFixedFormat 完成,不经过虚拟打印机:文案只报套件名
    assert info == "可用引擎: MS Office、WPS Office"
    EngineManager._cached_engines = None


def test_get_engine_info_wps_only():
    """仅 wps 可用 → 信息只含 WPS。

    覆盖 engine_manager.py 行 148-151 的 wps 分支。
    """
    EngineManager._cached_engines = {"office": False, "wps": True}
    em = EngineManager()
    info = em.get_engine_info()
    assert "WPS" in info
    assert "MS Office" not in info
    EngineManager._cached_engines = None


def test_get_engine_info_none_available():
    """都不可用 → '未检测到Office软件'。

    覆盖 engine_manager.py 行 153-154。
    """
    EngineManager._cached_engines = {"office": False, "wps": False}
    em = EngineManager()
    assert em.get_engine_info() == "未检测到Office软件"
    EngineManager._cached_engines = None


def test_get_engine_info_detecting_when_no_cache():
    """无缓存且 use_cache=True → '正在检测...'。

    覆盖 engine_manager.py 行 142-143。
    """
    EngineManager._cached_engines = None
    em = EngineManager()
    assert em.get_engine_info(use_cache=True) == "正在检测可用引擎..."
    EngineManager._cached_engines = None


def test_get_prog_id_auto_prefers_ms_office():
    """auto 引擎:微软 ProgID 仍绑定微软 → 首选 MS Office ProgID(第一个尝试的)。

    覆盖 engine_manager.py 行 219-223。首选不参考套件级检测,见
    test_preferred_prog_id_is_the_first_one_tried。
    """
    em = EngineManager()
    assert em._get_prog_id("word") == "Word.Application"
    assert em._get_prog_id("excel") == "Excel.Application"
    assert em._get_prog_id("ppt") == "PowerPoint.Application"


def test_get_prog_id_auto_wps_only(monkeypatch):
    """auto 引擎:仅 wps 可用 → 返回 WPS ProgID。

    覆盖 engine_manager.py 行 221-222。"仅 WPS 可用"按本 kind 判定:微软 ProgID
    读不到微软服务器的绑定(未安装,或被 WPS 兼容模式接管),且 WPS 在册。
    """
    from file_toolbox.common import office_session

    monkeypatch.setattr(office_session, "prog_id_clsid", lambda prog_id: None, raising=False)
    _registered_prog_ids(monkeypatch, {"kwps.application"})  # 不依赖本机是否装了 WPS

    assert EngineManager()._get_prog_id("word") == "KWPS.Application"


def test_get_prog_id_explicit_wps():
    """显式 engine=wps → 返回 WPS ProgID(不看检测结果)。

    覆盖 engine_manager.py 行 224-225。
    """
    em = EngineManager()
    assert em._get_prog_id("excel", engine="wps") == "Ket.Application"


def test_get_prog_id_explicit_ms_office():
    """显式非 auto 非 wps → 返回 MS Office ProgID。

    覆盖 engine_manager.py 行 226。
    """
    em = EngineManager()
    assert em._get_prog_id("ppt", engine="office") == "PowerPoint.Application"


def test_prog_ids_to_try_wps_engine():
    """engine=wps → [wps, ms] 顺序(优先 WPS,回退 MS)。

    覆盖 engine_manager.py 行 231-232。
    """
    em = EngineManager()
    assert em._prog_ids_to_try("word", "wps") == ["KWPS.Application", "Word.Application"]


def test_prog_ids_to_try_auto_engine():
    """engine=auto → [ms, wps] 顺序(优先 MS,回退 WPS)。

    覆盖 engine_manager.py 行 233-234。
    """
    em = EngineManager()
    assert em._prog_ids_to_try("excel", "auto") == ["Excel.Application", "Ket.Application"]
    assert em._prog_ids_to_try("ppt", "office") == ["PowerPoint.Application", "KWPP.Application"]


def test_async_detect_body_swallows_exception(monkeypatch):
    """_detect_available_engines 抛异常 → except 捕获并记日志,不波及调用线程。

    覆盖 engine_manager.py 行 210-211。
    """
    em = EngineManager()
    monkeypatch.setattr(
        em, "_detect_available_engines", lambda **k: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    # 不抛异常即通过(异常被吞)
    em._async_detect_body(callback=lambda info: None)


def test_init_word_raises_on_non_windows(monkeypatch):
    """非 win32 平台 init_word → RuntimeError。

    覆盖 engine_manager.py 行 278(经 _init_office_app 行 238-239)。
    """
    em = EngineManager()
    monkeypatch.setattr(
        "file_toolbox.core.batch_pdf.engine_manager.sys", type("S", (), {"platform": "linux"})()
    )
    try:
        em.init_word()
        raise AssertionError("应抛 RuntimeError")
    except RuntimeError as e:
        assert "Windows" in str(e)


def test_init_excel_raises_on_non_windows(monkeypatch):
    """非 win32 平台 init_excel → RuntimeError。覆盖行 282。"""
    em = EngineManager()
    monkeypatch.setattr(
        "file_toolbox.core.batch_pdf.engine_manager.sys", type("S", (), {"platform": "linux"})()
    )
    try:
        em.init_excel()
        raise AssertionError()
    except RuntimeError:
        pass


def test_init_ppt_raises_on_non_windows(monkeypatch):
    """非 win32 平台 init_ppt → RuntimeError。覆盖行 286。"""
    em = EngineManager()
    monkeypatch.setattr(
        "file_toolbox.core.batch_pdf.engine_manager.sys", type("S", (), {"platform": "linux"})()
    )
    try:
        em.init_ppt()
        raise AssertionError()
    except RuntimeError:
        pass


# ---------------------------------------------------------------------------
# COM 真路径(mock DispatchEx):_init_office_app 缓存/切换/失败、_try_detect、close。
# 本机 Windows(pywin32 已装)与 CI Windows runner 上 import win32com.client 成功,
# DispatchEx 被 monkeypatch 替换为 mock,不触发真实 Office(Task142 后 init_office_app
# 统一走 DispatchEx,且 Quit 由 dispose_office_app 按空集合门控)。
# ---------------------------------------------------------------------------


def _stub_dispatch(monkeypatch, *, return_value=None, side_effect=None):
    """替换 win32com.client.DispatchEx,返回 mock 便于断言调用次数与参数。"""
    import win32com.client

    dispatch = MagicMock()
    if side_effect is not None:
        dispatch.side_effect = side_effect
    elif return_value is not None:
        dispatch.return_value = return_value
    monkeypatch.setattr(win32com.client, "DispatchEx", dispatch)
    return dispatch


def test_init_office_app_success_and_cache(monkeypatch, engine_cache_stub):
    """_init_office_app 首次 Dispatch 成功 → 缓存实例;同引擎再调 → 复用,不重复 Dispatch。

    覆盖 engine_manager.py 行 246-247(缓存复用分支)。
    适配说明(Issue #123):成功路径新增证据喂养(engine_cache_stub 隔离落盘)。
    """
    em = EngineManager()
    app = MagicMock()
    dispatch = _stub_dispatch(monkeypatch, return_value=app)

    # 首次初始化 word(auto 引擎,且 _detect 默认返回 office 可用 → ms_prog_id)
    EngineManager._cached_engines = {"office": True, "wps": True}
    first = em.init_word()
    assert first is app
    assert dispatch.call_count == 1

    # 同引擎再调:缓存命中,不重复 Dispatch
    second = em.init_word()
    assert second is app
    assert dispatch.call_count == 1  # 仍是 1
    EngineManager._cached_engines = None


def test_init_office_app_engine_switch_quits_old(monkeypatch, engine_cache_stub):
    """引擎切换(已有实例 + 引擎变了)→ 旧实例 Quit 被调用,再 Dispatch 新的。

    覆盖 engine_manager.py 行 250-254(释放旧实例)。
    适配说明(Issue #123):成功路径新增证据喂养(engine_cache_stub 隔离落盘)。
    """
    em = EngineManager()
    old_app = MagicMock()
    old_app.Documents.Count = 0  # 专属应用 Quit 前置条件:集合已清空
    new_app = MagicMock()
    # 第一次 Dispatch 返回 old_app,第二次返回 new_app
    dispatch = _stub_dispatch(monkeypatch, side_effect=[old_app, new_app])

    EngineManager._cached_engines = {"office": True, "wps": True}
    em.init_word(engine="office")  # ms_prog_id → Word.Application
    assert dispatch.call_count == 1

    # 切换到 wps 引擎 → 旧实例经 dispose Quit(Count==0),再 Dispatch 新的
    em.init_word(engine="wps")
    old_app.Quit.assert_called_once()
    assert dispatch.call_count == 2
    EngineManager._cached_engines = None


def test_init_office_app_all_progid_fail_raises(monkeypatch):
    """所有 ProgID 都 Dispatch 失败 → RuntimeError(含 last_error)。

    覆盖 engine_manager.py 行 259-274(回退循环 + raise)。
    """
    em = EngineManager()
    _stub_dispatch(monkeypatch, side_effect=RuntimeError("no office"))

    EngineManager._cached_engines = {"office": True, "wps": True}
    try:
        em.init_word()
        raise AssertionError("应抛 RuntimeError")
    except RuntimeError as e:
        assert "无法启动" in str(e) or "Word" in str(e)
    EngineManager._cached_engines = None


def test_init_office_app_falls_back_to_wps(monkeypatch, engine_cache_stub):
    """ms_prog_id 失败 → 回退到 wps_prog_id 并成功。

    覆盖 engine_manager.py 行 259-269(ProgID 回退顺序)。
    适配说明(Issue #123):成功路径新增证据喂养(engine_cache_stub 隔离落盘)。
    """
    em = EngineManager()
    wps_app = MagicMock()
    # 第一个 ProgID(ms)失败,第二个(wps)成功
    dispatch = _stub_dispatch(monkeypatch, side_effect=[RuntimeError("ms fail"), wps_app])

    EngineManager._cached_engines = {"office": True, "wps": True}
    result = em.init_word()
    assert result is wps_app
    assert dispatch.call_count == 2
    EngineManager._cached_engines = None


def test_try_detect_success_returns_true_and_quits(monkeypatch):
    """_try_detect:Dispatch 成功 → True 且空集合应用 Quit 被调。

    覆盖 engine_manager.py 成功路径;Quit 由 dispose_office_app 执行,需显式
    Documents.Count = 0 假件满足门控。
    """
    app = MagicMock()
    app.Documents.Count = 0
    _stub_dispatch(monkeypatch, return_value=app)

    logs: list[str] = []
    assert EngineManager._try_detect("Word.Application", lambda m: logs.append(m)) is True
    app.Quit.assert_called_once()
    assert logs == []  # 成功不记日志


def test_try_detect_failure_returns_false_and_logs(monkeypatch):
    """_try_detect:Dispatch 抛异常 → False 且 log 被调用。

    覆盖 engine_manager.py 行 84-86(失败路径)。
    """
    _stub_dispatch(monkeypatch, side_effect=RuntimeError("no office"))

    logs: list[str] = []
    assert EngineManager._try_detect("Word.Application", lambda m: logs.append(m)) is False
    assert len(logs) == 1
    assert "no office" in logs[0]


def test_try_detect_quit_failure_still_returns_true(monkeypatch):
    """_try_detect:Dispatch 成功但 Quit 抛异常 → 仍返回 True(非严格 dispose 吞掉)。

    覆盖 _try_detect 的安全释放路径:探测性创建的应用释放失败不影响可用性判定。
    """
    app = MagicMock()
    app.Documents.Count = 0  # 满足 Quit 门控,让 Quit 真正被调用并抛错
    app.Quit.side_effect = RuntimeError("quit failed")
    _stub_dispatch(monkeypatch, return_value=app)

    assert EngineManager._try_detect("Word.Application", lambda m: None) is True
    app.Quit.assert_called_once()


def test_close_quits_apps_and_clears(monkeypatch):
    """close:有 app 时经 dispose Quit、置 None;_from_del=False 时执行 gc.collect。

    Quit 门控要求 Documents/Workbooks.Count == 0(显式假件)。
    """
    em = EngineManager()
    word_app = MagicMock()
    word_app.Documents.Count = 0
    excel_app = MagicMock()
    excel_app.Workbooks.Count = 0
    em._word_app = word_app
    em._excel_app = excel_app
    em._current_word_engine = "Word.Application"
    em._current_excel_engine = "Excel.Application"

    em.close(_from_del=False)
    word_app.Quit.assert_called_once()
    excel_app.Quit.assert_called_once()
    assert em._word_app is None
    assert em._excel_app is None
    assert em._current_word_engine is None
    assert em._current_excel_engine is None


def test_close_skips_gc_when_from_del(monkeypatch):
    """close(_from_del=True):finalizer 路径不发任何 COM 调用,也不触发 gc.collect。

    __del__ 不保证处于创建线程,COM 释放必须走显式 close;此路径下既不 Quit
    也不 gc.collect(防 0xc0000374 堆损坏)。
    """
    import gc

    em = EngineManager()
    word_app = MagicMock()
    word_app.Documents.Count = 0
    em._word_app = word_app
    em._current_word_engine = "Word.Application"
    gc_collect = MagicMock()
    monkeypatch.setattr(gc, "collect", gc_collect)

    em.close(_from_del=True)
    gc_collect.assert_not_called()
    word_app.Quit.assert_not_called()  # 不发 COM 调用


def test_close_with_no_apps_does_nothing(monkeypatch):
    """close:无任何 app 时正常返回,不报错。"""
    em = EngineManager()
    em.close()  # 无 app,不抛异常即通过


def test_detect_engines_async_starts_thread_and_invokes_callback(monkeypatch):
    """detect_engines_async 启动 daemon 线程,经 single-flight 投递调 callback。

    适配说明(Issue #123):投递改由 _serve_flight 负责,_run_async_detect 不再
    逐请求携带 callback,故改为 mock 可测核心体 _async_detect_body(真实线程 +
    真实投递路径)。
    """
    em = EngineManager()
    captured = {}

    monkeypatch.setattr(
        EngineManager, "_async_detect_body", lambda self, callback=None: "Word.Application"
    )
    em.detect_engines_async(callback=lambda info: captured.setdefault("info", info))

    deadline = time.time() + 5
    while "info" not in captured and time.time() < deadline:
        time.sleep(0.01)
    assert captured.get("info") == "Word.Application"


# ---------------------------------------------------------------------------
# F8:异步探测线程的 engine_cache 读/写必须落在调用线程捕获的数据根 policy
# ---------------------------------------------------------------------------


def test_async_detect_reads_cache_in_caller_data_root(monkeypatch, tmp_path):
    """F8 回归:探测线程读持久缓存必须命中调用方根内记录(hit),不得读 cwd 根。

    ContextVar 不随线程继承:旧实现探测线程回落 CLI cwd policy,读的是
    cwd/.file_toolbox(missing),还会把双无结论落盘到 cwd 根。真实 engine_cache
    适配器不 stub,TTL/结构校验链路保持原样。
    """
    import json as json_module

    from file_toolbox.common.paths import GuiDataRootPolicy, use_data_root_policy

    gui_root = tmp_path / "gui-root"
    gui_data = gui_root / ".file_toolbox"
    gui_data.mkdir(parents=True)
    (gui_data / "settings.json").write_text(
        json_module.dumps(
            {"pdf_engine_cache": {"office": True, "wps": False, "verified_at": time.time()}}
        ),
        encoding="utf-8",
    )
    cwd_root = tmp_path / "cwd-root"
    cwd_root.mkdir()
    monkeypatch.chdir(cwd_root)
    # 注册表预筛与持久记录一致 → hit,不触发双无落盘
    monkeypatch.setattr(
        EngineManager,
        "_probe_registry",
        staticmethod(lambda prog_id: prog_id == "Word.Application"),
    )

    done = threading.Event()
    em = EngineManager()
    with use_data_root_policy(GuiDataRootPolicy(gui_root)):
        em.detect_engines_async(callback=lambda _info: done.set())
    assert done.wait(timeout=5), "异步探测未在 5s 内完成"

    assert EngineManager._cache_source == "hit"  # 读到了调用方根内的记录
    assert not (cwd_root / ".file_toolbox").exists(), "探测线程不得读写 cwd 根"


def test_async_detect_saves_in_caller_data_root(monkeypatch, tmp_path):
    """F8 回归:双无结论的落盘必须写进调用方根,cwd 根不得出现任何文件。"""
    import json as json_module

    from file_toolbox.common.paths import GuiDataRootPolicy, use_data_root_policy

    gui_root = tmp_path / "gui-root"
    cwd_root = tmp_path / "cwd-root"
    cwd_root.mkdir()
    monkeypatch.chdir(cwd_root)
    monkeypatch.setattr(EngineManager, "_probe_registry", staticmethod(lambda _prog_id: False))

    done = threading.Event()
    em = EngineManager()
    with use_data_root_policy(GuiDataRootPolicy(gui_root)):
        em.detect_engines_async(callback=lambda _info: done.set())
    assert done.wait(timeout=5), "异步探测未在 5s 内完成"

    saved = json_module.loads(
        (gui_root / ".file_toolbox" / "settings.json").read_text(encoding="utf-8")
    )["pdf_engine_cache"]
    assert saved["office"] is False and saved["wps"] is False
    assert isinstance(saved["verified_at"], float)
    assert not (cwd_root / ".file_toolbox").exists(), "双无落盘不得写到 cwd 根"


# ---------------------------------------------------------------------------
# close:app.Quit 抛异常(行 302-303)
# ---------------------------------------------------------------------------


def test_close_quit_exception_logged(monkeypatch):
    """close 时 app.Quit 抛异常 → except 记日志,不中断;app 被置 None(即使 Quit 失败)。"""
    em = EngineManager()
    bad_app = MagicMock()
    bad_app.Documents.Count = 0  # 满足门控,让 Quit 被调用并抛错
    bad_app.Quit.side_effect = RuntimeError("quit boom")
    em._word_app = bad_app
    em._current_word_engine = "Word.Application"

    # 不应抛异常(非 strict 汇总为日志)
    em.close()

    bad_app.Quit.assert_called_once()
    assert em._word_app is None
    assert em._current_word_engine is None


def test_close_all_apps_quit_exception_continues(monkeypatch):
    """多个 app,某个 Quit 抛异常 → 继续关闭其余(异常不中断循环)。"""
    em = EngineManager()
    bad_word = MagicMock()
    bad_word.Documents.Count = 0
    bad_word.Quit.side_effect = RuntimeError("word quit boom")
    good_excel = MagicMock()
    good_excel.Workbooks.Count = 0
    em._word_app = bad_word
    em._excel_app = good_excel
    em._current_word_engine = "Word.Application"
    em._current_excel_engine = "Excel.Application"

    em.close()

    # 两个 Quit 都被调用(异常不中断循环)
    bad_word.Quit.assert_called_once()
    good_excel.Quit.assert_called_once()
    assert em._word_app is None
    assert em._excel_app is None


def test_close_strict_aggregates_quit_failures(monkeypatch):
    """close(strict=True):释放失败汇总为 ExceptionGroup,不静默丢弃任一错误。"""
    em = EngineManager()
    word_app = MagicMock()
    word_app.Documents.Count = 0
    word_app.Quit.side_effect = RuntimeError("word quit boom")
    excel_app = MagicMock()
    excel_app.Workbooks.Count = 0
    excel_app.Quit.side_effect = RuntimeError("excel quit boom")
    em._word_app = word_app
    em._excel_app = excel_app
    em._current_word_engine = "Word.Application"
    em._current_excel_engine = "Excel.Application"

    with pytest.raises(ExceptionGroup, match="Office 释放失败") as exc_info:
        em.close(strict=True)

    assert len(exc_info.value.exceptions) == 2  # 两个应用的失败都被汇总
    assert em._word_app is None
    assert em._excel_app is None


# ---------------------------------------------------------------------------
# 线程绑定:COM 会话属于创建线程,跨线程初始化/释放必须显式拒绝
# ---------------------------------------------------------------------------


def test_init_office_app_rejects_foreign_thread_session():
    """会话属于其它线程时再 init → RuntimeError(不得跨线程复用 COM 引用)。"""
    em = EngineManager()
    em._office_thread = threading.get_ident() + 1  # 模拟另一线程创建的会话

    with pytest.raises(RuntimeError, match="另一线程"):
        em.init_word()


def test_close_rejects_foreign_thread_release():
    """非创建线程 close → RuntimeError(finalizer 路径除外,见 _from_del 测试)。"""
    em = EngineManager()
    em._office_thread = threading.get_ident() + 1

    with pytest.raises(RuntimeError, match="创建线程"):
        em.close()


# ---------------------------------------------------------------------------
# 套件归属按 ProgID 实际绑定的 COM 类判定:WPS「兼容第三方系统和软件」会把
# Word.Application 等微软 ProgID 改绑到 WPS 的类——注册表里名字还在,实际是 WPS。
# ---------------------------------------------------------------------------

_MS_WORD_CLSID = "{000209ff-0000-0000-c000-000000000046}"
_MS_EXCEL_CLSID = "{00024500-0000-0000-c000-000000000046}"
_MS_PPT_CLSID = "{91493441-5a91-11cf-8700-00aa0060263b}"
_WPS_WRITER_CLSID = "{000209ff-0000-4b30-a977-d214852036ff}"
_WPS_ET_CLSID = "{45540001-5750-5300-4b49-4e47534f4655}"
_WPS_PPT_CLSID = "{44720441-94bf-4940-926d-4f38fecf2a48}"


def _registered_prog_ids(monkeypatch, registered: set[str]) -> None:
    """模拟 HKCR:只有 registered(小写 ProgID)对应的键存在。"""
    winreg = pytest.importorskip("winreg")

    def fake_open(root, subkey, *args, **kwargs):
        if subkey.lower() in registered:
            return object()
        raise FileNotFoundError(subkey)

    monkeypatch.setattr(winreg, "OpenKey", fake_open)
    monkeypatch.setattr(winreg, "CloseKey", lambda handle: None)


@pytest.mark.parametrize(
    ("prog_id", "bound", "expected"),
    [
        ("Word.Application", _MS_WORD_CLSID, "office"),  # 微软原厂服务器
        ("Word.Application", _WPS_WRITER_CLSID, "wps"),  # 与 KWPS.Application 是同一个 COM 类
        ("Word.Application", "{11111111-2222-3333-4444-555555555555}", None),  # 未知服务器
        ("Word.Application", None, None),  # 读不到绑定
        ("KWPS.Application", _WPS_WRITER_CLSID, "wps"),
        ("ET.Application", _MS_WORD_CLSID, None),  # 不在配置表内
    ],
)
def test_engine_suite_for_prog_id_follows_binding(monkeypatch, prog_id, bound, expected):
    """MS ProgID 只有仍绑定微软固定应用类才归 office;被改绑到 WPS 的类即归 wps。"""
    from file_toolbox.common import office_session

    bindings = {"Word.Application": bound, "KWPS.Application": _WPS_WRITER_CLSID}
    monkeypatch.setattr(office_session, "prog_id_clsid", bindings.get)

    assert _engine_suite_for_prog_id(prog_id) == expected


def test_genuine_dual_suite_detection_is_unchanged(monkeypatch):
    """微软原厂与 WPS 并存(未开兼容模式):两套件如实检测,不受归属校验影响。"""
    _registered_prog_ids(monkeypatch, {"word.application", "kwps.application"})

    assert EngineManager()._detect_available_engines() == {"office": True, "wps": True}


def test_wps_bound_office_prog_id_is_not_detected_as_ms_office(monkeypatch, wps_compat_mode):
    """只装 WPS 且开启兼容模式:Word.Application 在册,但绑定的是 WPS 的类。

    旧实现只看键是否存在,把一台没有微软 Office 的机器报成"MS Office 可用"。
    """
    _registered_prog_ids(monkeypatch, {"word.application", "kwps.application"})
    em = EngineManager()

    assert em._detect_available_engines() == {"office": False, "wps": True}
    assert em.get_engine_info() == "可用引擎: WPS Office"
    assert _probe_registry_outcome("Word.Application").registered is False
    assert _probe_registry_outcome("KWPS.Application").registered is True


def test_unresolvable_office_binding_is_not_detected_as_ms_office(monkeypatch):
    """微软 ProgID 键在册但绑定确认不存在(CLSID、CurVer 都没有):COM 同样无法
    激活,不算检测到。

    绑定校验只针对微软 ProgID;WPS 自己的 ProgID 仍按键是否存在判定。
    """
    from file_toolbox.common import office_session

    _registered_prog_ids(monkeypatch, {"word.application", "kwps.application"})
    monkeypatch.setattr(office_session, "prog_id_clsid", lambda prog_id: None)

    assert EngineManager()._detect_available_engines() == {"office": False, "wps": True}


def test_office_binding_read_error_is_probe_error_not_missing(fake_hkcr):
    """微软 ProgID 键在册但读取其绑定失败(权限等):是检测错误,不得当作未安装。

    PROBE_ERROR 与 MISSING 严格区分是既有契约;吞掉读取错误会让页面把检测
    故障显示成"未检测到"并缓存该结论。走真实解析函数,只在注册表层注入读取失败。
    """
    fake_hkcr(
        {"Word.Application": PermissionError("denied"), "KWPS.Application": _WPS_WRITER_CLSID}
    )

    outcome = _probe_registry_outcome("Word.Application")
    assert outcome.registered is None
    assert "denied" in outcome.detail
    assert _probe_registry_outcome("KWPS.Application").registered is True
    # 套件级 bool 视图保持既有语义:检测错误同样不算可用
    assert EngineManager()._detect_available_engines() == {"office": False, "wps": True}


def test_force_refresh_does_not_dispatch_wps_bound_office_prog_id(monkeypatch, wps_compat_mode):
    """显式重检(真 Dispatch)同样不把被接管的微软 ProgID 记为 MS Office。"""
    dispatched: list[str] = []

    def fake_try_detect(prog_id, log):
        dispatched.append(prog_id)
        return True

    monkeypatch.setattr(EngineManager, "_try_detect", staticmethod(fake_try_detect))

    assert EngineManager()._detect_available_engines(force_refresh=True) == {
        "office": False,
        "wps": True,
    }
    assert dispatched == ["KWPS.Application"]


def test_wps_bound_office_prog_id_success_is_recorded_as_wps(
    monkeypatch, wps_compat_mode, engine_cache_stub
):
    """经被接管的 Word.Application 建会话成功:成功的是 WPS,证据必须记到 WPS。

    旧实现按 ProgID 名字把证据记到 office:缓存落盘"MS Office 可用",页面显示
    "MS Office 已验证可用",而真正响应的是 WPS。
    """
    _registered_prog_ids(monkeypatch, {"word.application", "kwps.application"})
    app = MagicMock()
    app.Documents.Count = 0  # 专属应用 Quit 的前置条件;否则下面的断言在旧实现上同样成立
    _stub_dispatch(monkeypatch, return_value=app)
    em = EngineManager()

    assert em.init_word("office") is app

    assert EngineManager._verified_kinds == {"word": "wps"}
    assert engine_cache_stub["saved"] == [{"office": False, "wps": True}]
    em.close()
    app.Quit.assert_not_called()  # 借用的 WPS 会话收尾不 Quit


def test_auto_engine_reuses_session_on_wps_compat_machine(
    monkeypatch, wps_compat_mode, engine_cache_stub
):
    """被接管的机器上 auto 引擎直接用 WPS ProgID,连续转换只建一次会话。

    Word.Application 名字还在且同样会 Dispatch 成功(响应的是 WPS);auto 不绕经
    它:首选与登记的都是 KWPS.Application,下一个文件复用会话,不多出全量 GC、
    一次 Dispatch 与一次缓存落盘。
    """
    _registered_prog_ids(monkeypatch, {"word.application", "kwps.application"})
    app = MagicMock()
    app.Documents.Count = 0  # 专属应用 Quit 的前置条件;否则下面的断言在旧实现上同样成立
    dispatch = _stub_dispatch(monkeypatch, return_value=app)
    em = EngineManager()

    assert em.init_word() is app
    assert em.init_word() is app

    assert [call.args[0] for call in dispatch.call_args_list] == ["KWPS.Application"]
    assert len(engine_cache_stub["saved"]) == 1
    em.close()
    app.Quit.assert_not_called()


@pytest.mark.parametrize(
    ("engine", "expected"),
    [
        ("auto", ["KWPS.Application"]),
        ("office", ["Word.Application", "KWPS.Application"]),
        ("wps", ["KWPS.Application", "Word.Application"]),
    ],
)
def test_wps_bound_office_prog_id_is_skipped_only_in_auto(
    monkeypatch, wps_compat_mode, engine, expected
):
    """只有 auto 跳过被接管的微软 ProgID;显式选择引擎时尝试顺序不变。"""
    _registered_prog_ids(monkeypatch, {"kwps.application"})  # auto 直接用 WPS 的前提:WPS 在册
    assert EngineManager()._prog_ids_to_try("word", engine) == expected


# ---------------------------------------------------------------------------
# auto 的首选 ProgID 与尝试顺序。首选即 _prog_ids_to_try 的第一个:
# _init_office_app_locked 以"已登记的 ProgID == 首选"判断会话能否复用,建会话却按
# 尝试顺序进行。套件级检测只看 Word,各应用的绑定归属不一致时照搬它就不一致。
# ---------------------------------------------------------------------------

_APPS = {
    # kind: (微软 ProgID, 微软应用 CLSID, WPS ProgID, WPS 应用 CLSID)
    "word": ("Word.Application", _MS_WORD_CLSID, "KWPS.Application", _WPS_WRITER_CLSID),
    "excel": ("Excel.Application", _MS_EXCEL_CLSID, "Ket.Application", _WPS_ET_CLSID),
    "ppt": ("PowerPoint.Application", _MS_PPT_CLSID, "KWPP.Application", _WPS_PPT_CLSID),
}
_BINDING_STATES = ("ms-bound", "taken-over", "unbound", "read-error")


def _binding_state(kind: str, state: str) -> str | None | OSError:
    """本 kind 微软 ProgID 的绑定:微软原厂类、同 kind 的 WPS 类、读不到、读取失败。"""
    _ms_prog_id, ms_clsid, _wps_prog_id, wps_clsid = _APPS[kind]
    return {
        "ms-bound": ms_clsid,
        "taken-over": wps_clsid,
        "unbound": None,
        "read-error": PermissionError("denied"),
    }[state]


def _bind_prog_ids(monkeypatch, bindings: dict[str, str | None | OSError]) -> None:
    """安装 ProgID → 绑定表:值为 CLSID、None(读不到绑定)或读取时抛的异常。"""
    from file_toolbox.common import office_session

    def resolve(prog_id: str) -> str | None:
        bound = bindings.get(prog_id)
        if isinstance(bound, OSError):
            raise bound
        return bound

    monkeypatch.setattr(office_session, "prog_id_clsid", resolve, raising=False)


def _unexpected_detection(*_args: object, **_kwargs: object) -> dict[str, bool]:
    raise AssertionError("首选 ProgID 不应参考只看 Word 的套件级检测")


@pytest.mark.parametrize(
    ("word_bound", "excel_bound", "detected", "expected"),
    [
        pytest.param(
            _MS_WORD_CLSID,
            _WPS_ET_CLSID,
            {"office": True, "wps": True},
            "Ket.Application",
            id="excel-taken-over",
        ),
        pytest.param(
            _WPS_WRITER_CLSID,
            _MS_EXCEL_CLSID,
            {"office": False, "wps": True},
            "Excel.Application",
            id="word-taken-over",
        ),
    ],
)
def test_auto_engine_reuses_session_when_apps_have_different_owners(
    monkeypatch, word_bound, excel_bound, detected, expected, engine_cache_stub
):
    """Word 与 Excel 归属不同套件时,auto 连续初始化 Excel 仍只建一次会话。

    套件级检测只看 Word:Word 仍是微软时报 office(哪怕 Excel 已被接管),Word
    被接管时报 WPS-only(哪怕 Excel 仍是微软)。首选若照搬套件级结论,就与按
    应用排出的尝试顺序不一致:已建的会话被当成"引擎切换",每个文件重建一次。
    """
    _bind_prog_ids(
        monkeypatch,
        {
            "Word.Application": word_bound,
            "Excel.Application": excel_bound,
            "KWPS.Application": _WPS_WRITER_CLSID,
            "Ket.Application": _WPS_ET_CLSID,
        },
    )
    _registered_prog_ids(
        monkeypatch,
        {"word.application", "excel.application", "kwps.application", "ket.application"},
    )
    excel_app = MagicMock()
    excel_app.Workbooks.Count = 0
    dispatch = _stub_dispatch(monkeypatch, return_value=excel_app)
    em = EngineManager()

    assert em._detect_available_engines() == detected  # 前置:套件级检测确实只看 Word

    assert em.init_excel() is excel_app
    assert em.init_excel() is excel_app
    assert em.init_excel() is excel_app

    assert [call.args[0] for call in dispatch.call_args_list] == [expected]
    assert len(engine_cache_stub["saved"]) == 1
    em.close()


@pytest.mark.parametrize("engine", ["auto", "office", "wps"])
@pytest.mark.parametrize("binding", _BINDING_STATES)
def test_preferred_prog_id_is_the_first_one_tried(monkeypatch, engine, binding):
    """回归护栏:首选 ProgID 恒为尝试顺序的第一个,不参考套件级检测。

    首选若改回按套件级检测结论选择,各应用绑定归属不一致或检测结论过期时,
    实际建起来的会话就与首选不符,每个文件都会被当成"引擎切换"重建。
    """
    monkeypatch.setattr(EngineManager, "_detect_available_engines", _unexpected_detection)
    for kind, (ms_prog_id, *_rest) in _APPS.items():
        # 本 kind 的微软 ProgID 处于待测状态,其余应用保持微软原厂 / WPS 自有绑定
        bindings: dict[str, str | None | OSError] = {
            spec[0]: _binding_state(kind, binding) if spec[0] == ms_prog_id else spec[1]
            for spec in _APPS.values()
        }
        bindings.update({spec[2]: spec[3] for spec in _APPS.values()})
        _bind_prog_ids(monkeypatch, bindings)
        for registered in ({"kwps.application", "ket.application", "kwpp.application"}, set()):
            _registered_prog_ids(monkeypatch, registered)
            em = EngineManager()

            first_tried = em._prog_ids_to_try(kind, engine)[0]

            assert em._get_prog_id(kind, engine) == first_tried, (kind, registered)


@pytest.mark.parametrize("wps_registered", [True, False], ids=["wps-registered", "wps-missing"])
@pytest.mark.parametrize(
    ("binding", "expected_if_wps_registered"),
    [
        pytest.param("ms-bound", ["Word.Application", "KWPS.Application"], id="ms-bound"),
        pytest.param("taken-over", ["KWPS.Application"], id="taken-over"),
        pytest.param("unbound", ["KWPS.Application"], id="unbound"),
        pytest.param("read-error", ["Word.Application", "KWPS.Application"], id="read-error"),
    ],
)
def test_auto_engine_skips_ms_prog_id_only_if_it_cannot_start_microsoft_app(
    monkeypatch, binding, expected_if_wps_registered, wps_registered
):
    """auto 只在微软 ProgID 已确认启动不了微软应用、且 WPS 在册时才跳过它。

    "已确认"指被改绑到别的服务器,或读不到任何绑定。绑定读取失败(权限等)时
    它可能仍能启动微软应用;WPS 未在册时,它若被别的服务器接管且能响应,照旧
    先试才有会话可用。
    """
    _bind_prog_ids(
        monkeypatch,
        {
            "Word.Application": _binding_state("word", binding),
            "KWPS.Application": _WPS_WRITER_CLSID,
        },
    )
    _registered_prog_ids(monkeypatch, {"kwps.application"} if wps_registered else set())

    expected = (
        expected_if_wps_registered if wps_registered else ["Word.Application", "KWPS.Application"]
    )

    assert EngineManager()._prog_ids_to_try("word", "auto") == expected


def test_auto_engine_still_tries_ms_prog_id_when_its_binding_is_unreadable(
    monkeypatch, engine_cache_stub
):
    """绑定读取失败(权限等)时 auto 仍先试微软 ProgID:它可能仍能启动微软应用。

    只装了 MS Office 的机器若因为读不到绑定就跳过它,会直接失败。连续初始化
    复用同一会话;归属无法判定的成功不记成任何套件的证据,收尾按借用处理。
    """
    _bind_prog_ids(
        monkeypatch,
        {
            "Word.Application": PermissionError("denied"),
            "KWPS.Application": _WPS_WRITER_CLSID,
        },
    )
    app = MagicMock()
    app.Documents.Count = 0  # 专属应用 Quit 的前置条件;否则下面的断言在旧实现上同样成立
    dispatch = _stub_dispatch(monkeypatch, return_value=app)
    em = EngineManager()

    assert em.init_word() is app
    assert em.init_word() is app

    assert [call.args[0] for call in dispatch.call_args_list] == ["Word.Application"]
    assert EngineManager._verified_kinds == {}
    assert engine_cache_stub["saved"] == []
    em.close()
    app.Quit.assert_not_called()


def test_auto_engine_uses_rebound_ms_prog_id_when_wps_is_absent(monkeypatch, engine_cache_stub):
    """微软 ProgID 被别的服务器接管且 WPS 未在册:auto 照旧经它建会话(借用)。

    只试 WPS 会让这台机器直接失败;经被接管的 ProgID 仍能得到可用会话,只是
    归属无法判定:不记证据、收尾不 Quit。连续初始化复用同一会话。
    """
    _bind_prog_ids(monkeypatch, {"Word.Application": "{11111111-2222-3333-4444-555555555555}"})
    _registered_prog_ids(monkeypatch, {"word.application"})
    app = MagicMock()
    app.Documents.Count = 0
    dispatch = _stub_dispatch(monkeypatch, return_value=app)
    em = EngineManager()

    assert em.init_word() is app
    assert em.init_word() is app

    assert [call.args[0] for call in dispatch.call_args_list] == ["Word.Application"]
    assert EngineManager._verified_kinds == {}
    assert engine_cache_stub["saved"] == []
    em.close()
    app.Quit.assert_not_called()


@pytest.mark.parametrize("state", ["ms-bound", "taken-over", "unbound", "read-error"])
def test_only_owned_excel_can_select_a_local_device_for_pdf(monkeypatch, state, engine_cache_stub):
    from file_toolbox.core.batch_pdf import engine_manager

    _bind_prog_ids(
        monkeypatch,
        {"Excel.Application": _binding_state("excel", state), "Ket.Application": _WPS_ET_CLSID},
    )
    app = MagicMock()
    app.Workbooks.Count = 0
    app.ActivePrinter = "原设备"
    lookup = MagicMock(return_value="Microsoft Print to PDF on Ne07:")
    monkeypatch.setattr(engine_manager, "_pdf_device_for_wsd", lookup)
    _stub_dispatch(monkeypatch, return_value=app)
    manager = EngineManager()
    try:
        from pathlib import Path

        from file_toolbox.core.batch_pdf.converters.excel_converter import ExcelConverter

        assert manager.init_excel("office") is app
        assert app.ActivePrinter == "原设备"
        converter = ExcelConverter(manager)
        app.Workbooks.Open.side_effect = lambda *a, **k: MagicMock()
        ok, error = converter.convert(Path("临时.xlsx"), Path("临时.pdf"), {"engine": "office"})
        assert ok, error
        if state == "ms-bound":
            assert app.ActivePrinter == "Microsoft Print to PDF on Ne07:"
            lookup.assert_called_once_with("原设备")
        else:
            assert app.ActivePrinter == "原设备"
            lookup.assert_not_called()
    finally:
        manager.close(strict=True)


@pytest.mark.parametrize(
    "unavailable", [FileNotFoundError("缺少队列"), PermissionError("访问受限")]
)
def test_pdf_device_lookup_failure_never_discards_a_working_excel(
    monkeypatch, engine_cache_stub, unavailable
):
    from file_toolbox.core.batch_pdf import engine_manager

    _bind_prog_ids(monkeypatch, {"Excel.Application": _MS_EXCEL_CLSID})
    app = MagicMock()
    app.Workbooks.Count = 0
    app.ActivePrinter = "原设备"
    dispatch = _stub_dispatch(monkeypatch, return_value=app)
    lookup = MagicMock(side_effect=unavailable)
    monkeypatch.setattr(engine_manager, "_pdf_device_for_wsd", lookup)
    manager = EngineManager()
    try:
        assert manager.init_excel("office") is app
        manager.prepare_excel_pdf()
        lookup.assert_called_once_with("原设备")
        assert app.ActivePrinter == "原设备"
        dispatch.assert_called_once_with("Excel.Application")
    finally:
        manager.close(strict=True)
    app.Quit.assert_called_once_with()


@pytest.mark.parametrize("failure", [RuntimeError("设备不可用"), None])
def test_unavailable_pdf_driver_does_not_start_a_second_engine(
    monkeypatch, engine_cache_stub, failure, tmp_path
):
    from unittest.mock import PropertyMock

    from file_toolbox.core.batch_pdf import engine_manager
    from file_toolbox.core.batch_pdf.converters.excel_converter import ExcelConverter

    _bind_prog_ids(monkeypatch, {"Excel.Application": _MS_EXCEL_CLSID})
    app = MagicMock()
    app.Workbooks.Count = 0
    rejected = PropertyMock(side_effect=["原设备", failure, "原设备"])
    book = app.Workbooks.Open.return_value
    monkeypatch.setattr(type(app), "ActivePrinter", rejected, raising=False)
    dispatch = _stub_dispatch(monkeypatch, return_value=app)
    monkeypatch.setattr(
        engine_manager,
        "_pdf_device_for_wsd",
        lambda active: "Microsoft Print to PDF on Ne05:",
    )
    manager = EngineManager()
    try:
        assert manager.init_excel("office") is app
        ok, error = ExcelConverter(manager).convert(
            tmp_path / "source.xlsx", tmp_path / "out.pdf", {"engine": "office"}
        )
        assert not ok and "WSD" in error
        book.ExportAsFixedFormat.assert_not_called()
        book.Close.assert_called_once_with(False)
        rejected.assert_any_call("Microsoft Print to PDF on Ne05:")
        dispatch.assert_called_once_with("Excel.Application")
    finally:
        manager.close(strict=True)
    app.Quit.assert_called_once_with()


@pytest.mark.parametrize(
    ("port", "pdf", "expected"),
    [
        ("WSD-设备", "winspool,Ne08:", "Microsoft Print to PDF on Ne08:"),
        ("USB001", "winspool,Ne08:", None),
        ("WSD-设备", "winspool,不支持", None),
        ("WSD-设备", None, None),
    ],
)
def test_pdf_layout_uses_only_a_registered_pdf_port_for_a_wsd_default(
    monkeypatch, port, pdf, expected
):
    from contextlib import nullcontext

    from file_toolbox.core.batch_pdf.engine_manager import _pdf_device_for_wsd

    winreg = pytest.importorskip("winreg")
    data = {"Device": "办公室,winspool,Ne22:", "Port": port, "Microsoft Print to PDF": pdf}
    monkeypatch.setattr(winreg, "OpenKey", lambda root, key: nullcontext(key))
    monkeypatch.setattr(winreg, "QueryValueEx", lambda key, value: (data[value], 1))
    assert _pdf_device_for_wsd("办公室 on Ne22:") == expected
    assert _pdf_device_for_wsd("办公室 在 Ne22:") == (
        expected.replace(" on ", " 在 ") if expected else None
    )
    assert _pdf_device_for_wsd("其他设备 在 Ne22:") is None
