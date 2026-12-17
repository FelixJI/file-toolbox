"""设置页验收（#199）：真实 Qt、临时 settings.json 与本机模拟服务，不访问真实网络。"""

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from file_toolbox.common import settings
from file_toolbox.common.settings import update_many
from file_toolbox.common.tool_registry import TOOL_SPECS
from file_toolbox.core.document_ai import SETTINGS_KEY, ConnectionTestResult, ServiceConfig
from file_toolbox.gui import main_window as mw
from file_toolbox.gui import settings_page as sp
from file_toolbox.gui.home_preferences import PREFERENCE_KEY
from file_toolbox.gui.selftest_driver import SelftestUpdateCoordinator

SECRET = "FAKE-TOKEN-123"


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        state = self.server.state
        length = int(self.headers.get("Content-Length") or 0)
        state["requests"].append(
            (self.command, self.path, dict(self.headers), self.rfile.read(length))
        )
        status, body, delay = state["models"]
        if delay:
            time.sleep(delay)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def endpoint():
    state = {"requests": [], "models": (200, b'{"data": []}', 0)}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.state = state
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1", state
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def workspace(app, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    names: list[str] = []
    # 测试从不读取真实环境变量：解析器只记录被询问的变量名并返回假凭据。
    monkeypatch.setattr(sp, "environment_credential", lambda name: names.append(name) or SECRET)
    real_create = mw.create_tab

    def fake_page(spec):
        if spec.tool_id == "about":
            return real_create(spec)
        page = QWidget()
        page.setLayout(QVBoxLayout())
        page.layout().addWidget(QLineEdit())
        return page

    monkeypatch.setattr(mw, "create_tab", fake_page)
    windows: list[mw.MainWindow] = []

    def make(size=(1100, 640)):
        win = mw.MainWindow(SelftestUpdateCoordinator())
        windows.append(win)
        win.resize(*size)
        win.show()
        win.activateWindow()
        app.processEvents()
        return win

    yield make, names
    for win in reversed(windows):
        _settle(win, app)
        win.close()
        app.processEvents()


def _pump(app, predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()
    return predicate()


def _settle(win, app):
    page = win._settings_page
    if page is not None:
        page.begin_close()
        assert _pump(app, lambda: page._worker is None)


def _open(win, app):
    assert win.navigate_to("settings")
    app.processEvents()
    page = win._settings_page
    assert page is not None and win._stack.currentWidget() is page
    return page


def _fill(
    page, url, *, enabled=True, model="local-model", env="MY_TOKEN", plain=True, timeout=30.0
):
    page.chk_enable.setChecked(enabled)
    page.edit_endpoint.setText(url)
    page.edit_model.setText(model)
    page.edit_credential_env.setText(env)
    page.chk_plain_http.setChecked(plain)
    page.spin_timeout.setValue(timeout)
    page._set_test_status("")


def _texts(page):
    return " ".join(label.text() for label in page.findChildren(QLabel))


# --- 事务 ---


def test_update_many_commits_together_and_preserves_recent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings.set(
        PREFERENCE_KEY,
        {
            "favorites": ["rename"],
            "recent": ["rename", "mkdir"],
            "last_tool": "rename",
            "restore_last": True,
        },
    )
    settings.set("other", 1)
    update_many(
        {SETTINGS_KEY: lambda _: {"enabled": False}, PREFERENCE_KEY: sp.with_restore(False)}
    )
    home = settings.get(PREFERENCE_KEY)
    assert home["recent"] == ["rename", "mkdir"] and home["favorites"] == ["rename"]
    assert home["restore_last"] is False  # 只改恢复开关
    assert settings.get(SETTINGS_KEY) == {"enabled": False} and settings.get("other") == 1

    def boom(current):
        raise ValueError("bad")

    with pytest.raises(ValueError):
        update_many({SETTINGS_KEY: lambda _: {"enabled": True}, PREFERENCE_KEY: boom})
    assert settings.get(SETTINGS_KEY) == {"enabled": False}
    before = json.loads(settings._settings_path().read_text(encoding="utf-8"))

    def fail_save(data):
        raise OSError("disk")

    monkeypatch.setattr(settings, "_save", fail_save)
    with pytest.raises(OSError):
        update_many({SETTINGS_KEY: lambda _: {"enabled": True}})
    assert settings.get(SETTINGS_KEY) == {"enabled": False}
    assert json.loads(settings._settings_path().read_text(encoding="utf-8")) == before


def test_with_restore_and_describe_are_pure():
    assert sp.with_restore(False)({"recent": ["rename"], "restore_last": True}) == {
        "recent": ["rename"],
        "restore_last": False,
    }
    assert sp.with_restore(True)(None) == {"restore_last": True}
    ok = sp.describe(ConnectionTestResult(True, "ok", "连接成功"))
    assert "连接成功" in ok and "未发送文档" in ok
    failed = sp.describe(ConnectionTestResult(False, "auth_failed", "服务拒绝凭据"))
    assert "凭据" in failed and "本地工具不受影响" in failed
    lines = sp.environment_lines()
    assert lines[0].startswith("版本：") and "依赖声明（未检测）：" in lines
    assert not any(":\\" in line for line in lines)  # 不含绝对路径


# --- 导航入口 ---


def test_settings_entry_is_not_a_tool_and_records_no_history(workspace):
    make, _ = workspace
    win = make()
    assert win._stack.count() == 1 and "settings" not in {s.tool_id for s in TOOL_SPECS}
    nav = win._navigation
    assert nav._settings.text() == "设置" and nav._settings.accessibleName() == "设置"
    QTest.mouseClick(nav._settings, Qt.MouseButton.LeftButton)
    page = win._settings_page
    assert page is not None and win._current_tool_id == "settings"
    assert win._stack.currentWidget() is page and win._page_title.text() == "设置"
    assert nav._settings.isChecked() and not nav._about.isChecked() and not nav._home.isChecked()
    assert not win.btn_history.isEnabled() and win._history_key() is None
    assert win._page_containers == {}
    prefs = settings.get(PREFERENCE_KEY)
    assert prefs is None or (not prefs.get("recent") and prefs.get("last_tool") is None)
    # 「关于」仍是最低部入口；设置紧挨其上方。
    assert nav.height() - nav._about.geometry().bottom() <= 16
    assert nav._settings.geometry().bottom() <= nav._about.geometry().top()
    for target in (None, "about", "rename"):
        assert win.navigate_to(target)
        assert not nav._settings.isChecked()
    QTest.mouseClick(nav._settings, Qt.MouseButton.LeftButton)
    assert nav._settings.isChecked() and not nav._about.isChecked()
    assert win._stack.count() == 4  # 首页 + 关于 + rename + 设置


def test_narrow_window_keeps_captions_and_action_bar_visible(workspace):
    make, _ = workspace
    win = make(size=(633, 427))  # 950×640 物理 @150%
    nav = win._navigation
    assert nav.width() == 54 and nav._settings.text() == "" and not nav._settings.icon().isNull()
    assert nav.height() - nav._about.geometry().bottom() <= 16
    QTest.mouseClick(nav._settings, Qt.MouseButton.LeftButton)
    page = win._settings_page
    assert page is not None and win._current_tool_id == "settings" and nav._tree.isHidden()
    _fill(page, "http://127.0.0.1:8000/v1")
    assert page.save() and "已保存" in page.lbl_save.text()
    # 字段名固定可见：不换行、不被输入框挤掉；输入框在字段名右侧。
    fm = page.fontMetrics()
    pairs = {
        "服务地址": page.edit_endpoint,
        "模型": page.edit_model,
        "超时": page.spin_timeout,
        "凭据环境变量名": page.edit_credential_env,
    }
    labels = {label.text(): label for label in page.findChildren(QLabel)}
    for text, field in pairs.items():
        label = labels[text]
        assert label.isVisible() and label.width() >= fm.horizontalAdvance(text)
        assert label.heightForWidth(label.width()) <= fm.height() + 6  # 单行不换行
        assert field.x() >= label.x() + label.width() and field.width() > 150
    # 保存 / 取消 / 结果常驻底栏，不需滚动即可见；页面无水平滚动。
    for widget in (page.btn_save, page.btn_cancel, page.lbl_save):
        assert (
            widget.isVisible()
            and widget.mapTo(page, QPoint(0, 0)).y() >= page._scroll.geometry().bottom()
        )
        assert widget.mapTo(page, QPoint(0, widget.height())).y() <= page.height()
    assert page.lbl_save.width() > 100 and page.btn_save.width() <= 120
    assert page._scroll.horizontalScrollBar().maximum() == 0


def test_search_shortcut_from_settings_returns_to_same_page(workspace):
    make, _ = workspace
    win = make()
    page = _open(win, QApplication.instance())
    _fill(page, "http://127.0.0.1:8000/v1")
    QTest.keyClick(win, Qt.Key.Key_K, Qt.KeyboardModifier.ControlModifier)
    app = QApplication.instance()
    app.processEvents()
    assert win._current_tool_id is None and win._home.search.hasFocus()
    QTest.keyClick(win._home.search, Qt.Key.Key_Escape)
    app.processEvents()
    assert win._current_tool_id == "settings" and win._stack.currentWidget() is page
    assert page.edit_model.text() == "local-model"  # 未保存的输入保留


def test_locked_business_tabs_keep_settings_usable(workspace):
    make, _ = workspace
    win = make()
    assert win.navigate_to("rename")
    win._set_business_tabs_locked(True)
    assert win._business_actions_blocked()
    page = _open(win, QApplication.instance())
    assert page.isEnabled() and win._history_key() is None
    _fill(page, "http://127.0.0.1:8000/v1")
    assert page.save() and settings.get(SETTINGS_KEY)["enabled"] is True
    page.btn_about.click()
    assert win._current_tool_id == "about" and not win._update_worker.isRunning()
    assert win.navigate_to("settings") and win.navigate_to("rename")
    assert not win._rename_tab.isEnabled()  # 业务页仍锁定


# --- 表单：校验 / 保存 / 取消 / 同步 ---


def test_opening_navigating_and_saving_never_send_requests(workspace, monkeypatch):
    make, names = workspace
    win = make()
    sent = []
    monkeypatch.setattr(sp, "test_connection", lambda *a, **k: sent.append(a))

    def refuse(*args, **kwargs):
        raise AssertionError("打开、导航、保存都不得外发")

    monkeypatch.setattr(socket, "create_connection", refuse)
    page = _open(win, QApplication.instance())
    assert page.chk_enable.isChecked() is False  # 默认关闭
    assert not page.btn_test.isEnabled()
    _fill(page, "http://127.0.0.1:8000/v1", enabled=False, env="")
    assert page.save()
    assert sent == [] and names == []
    assert ServiceConfig.from_dict(settings.get(SETTINGS_KEY)) == ServiceConfig(
        endpoint="http://127.0.0.1:8000/v1", model="local-model", allow_plain_http=True
    )
    assert win.navigate_to(None) and win.navigate_to("settings")
    assert sent == [] and names == []


def test_invalid_input_and_cancel_keep_saved_values(workspace):
    make, _ = workspace
    win = make()
    page = _open(win, QApplication.instance())
    _fill(page, "http://127.0.0.1:8000/v1", plain=False)
    assert not page.save()
    assert "凭据" in page.lbl_save.text() and "明文" in page.lbl_save.text()
    assert settings.get(SETTINGS_KEY) is None
    page.edit_endpoint.setText("ftp://example.invalid")
    page.chk_plain_http.setChecked(True)
    assert not page.save() and settings.get(SETTINGS_KEY) is None
    page.edit_endpoint.setText("http://127.0.0.1:8000/v1")
    page.edit_credential_env.setText("sk-live abc")
    assert not page.save() and "环境变量名" in page.lbl_save.text()
    for pasted in ("ghp_" + "aB01" * 9, "abcdef12" * 4):
        page.edit_credential_env.setText(pasted)
        assert not page.save() and not page.btn_test.isEnabled()
        assert pasted not in page.lbl_save.text()
        assert settings.get(SETTINGS_KEY) is None
    page.edit_credential_env.setText("MY_TOKEN")
    assert page.save()
    saved = settings.get(SETTINGS_KEY)
    assert saved["credential_env"] == "MY_TOKEN" and saved["enabled"] is True
    page.edit_model.setText("")
    assert not page.save()
    page.btn_cancel.click()
    assert page.edit_model.text() == "local-model" and page.chk_enable.isChecked()
    assert page.lbl_save.text() == ""
    assert settings.get(SETTINGS_KEY) == saved


def test_credential_is_only_an_env_name_and_never_echoed(workspace, caplog):
    make, names = workspace
    win = make()
    page = _open(win, QApplication.instance())
    _fill(page, "http://127.0.0.1:8000/v1", env="MY_TOKEN")
    assert page.save()
    dumped = json.dumps(settings.get(SETTINGS_KEY))
    assert SECRET not in dumped and "MY_TOKEN" in dumped
    assert SECRET not in _texts(page) and SECRET not in caplog.text
    assert names == []  # 保存不解析凭据


def test_explanations_state_credential_scope_accurately(workspace):
    make, _ = workspace
    win = make()
    page = _open(win, QApplication.instance())
    text = _texts(page) + " " + page.chk_plain_http.text()
    assert "打开和保存设置不会读取凭据" in text
    assert "只请求模型列表、不发送文档" in text and "保存也不会授权批次发送" in text
    assert "不会读取或显示它的值" not in text
    assert "凭据" in page.chk_plain_http.text() and "明文" in page.chk_plain_http.text()


def test_restore_switch_stays_in_sync_with_home_both_ways(workspace):
    make, _ = workspace
    win = make()
    assert win.navigate_to("rename")  # 产生最近记录，之后保存不得覆盖
    assert win._home.restore.isChecked()
    page = _open(win, QApplication.instance())
    assert page.chk_restore.isChecked()
    page.chk_restore.setChecked(False)
    assert win.navigate_to("mkdir")
    assert not _open(win, QApplication.instance()).chk_restore.isChecked()
    assert page.save()
    assert win._home.restore.isChecked() is False and win._home_preferences.restore_last is False
    home = settings.get(PREFERENCE_KEY)
    assert home["restore_last"] is False and home["recent"] == ["mkdir", "rename"]
    page.chk_restore.setChecked(True)
    page.btn_cancel.click()
    assert page.chk_restore.isChecked() is False
    assert win.navigate_to(None)
    win._home.restore.click()
    assert win._home.restore.isChecked() and win._home_preferences.restore_last is True
    assert settings.get(PREFERENCE_KEY)["restore_last"] is True
    page = _open(win, QApplication.instance())
    assert page.chk_restore.isChecked()  # 首页改动实时反映到设置页


def test_home_preference_read_failure_merges_instead_of_clobbering(workspace, monkeypatch):
    make, _ = workspace
    settings.set(
        PREFERENCE_KEY, {"favorites": ["mkdir"], "recent": ["mkdir"], "restore_last": True}
    )
    monkeypatch.setattr(
        mw.HomePreferences,
        "load",
        classmethod(lambda cls, ids: (_ for _ in ()).throw(OSError("locked"))),
    )
    win = make()
    assert win._home_preferences_writable is False
    page = _open(win, QApplication.instance())
    page.chk_restore.setChecked(False)
    assert page.save()
    home = settings.get(PREFERENCE_KEY)
    assert home == {"favorites": ["mkdir"], "recent": ["mkdir"], "restore_last": False}
    assert win._home.restore.isChecked() is False
    assert win.navigate_to("rename")
    assert settings.get(PREFERENCE_KEY) == home  # 读失败后首页仍不覆盖原记录


def test_save_failure_keeps_memory_and_disk_unchanged(workspace, monkeypatch):
    make, _ = workspace
    win = make()
    page = _open(win, QApplication.instance())
    _fill(page, "http://127.0.0.1:8000/v1")
    assert page.save()
    before = settings.get(SETTINGS_KEY)
    monkeypatch.setattr(
        sp.settings, "update_many", lambda changes: (_ for _ in ()).throw(OSError())
    )
    page.chk_restore.setChecked(False)
    page.edit_model.setText("other")
    assert not page.save()
    assert "保存失败" in page.lbl_save.text()
    assert settings.get(SETTINGS_KEY) == before and win._home_preferences.restore_last is True
    page.btn_cancel.click()
    assert page.edit_model.text() == "local-model"


def test_invalid_stored_config_is_reported_not_overwritten(workspace):
    make, _ = workspace
    settings.set(SETTINGS_KEY, {"enabled": "yes"})
    win = make()
    page = _open(win, QApplication.instance())
    assert "无效" in page.lbl_save.text() and page.chk_enable.isChecked() is False
    assert settings.get(SETTINGS_KEY) == {"enabled": "yes"}


def test_open_failure_keeps_current_page_and_hides_paths(workspace, monkeypatch):
    make, _ = workspace
    win = make()
    assert win.navigate_to("about")

    def fail_get(key, default=None):
        raise OSError(13, "denied", "C:\\private\\.file_toolbox\\settings.json")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sp.settings, "get", fail_get)
        assert win.navigate_to("settings") is False
    assert win._current_tool_id == "about" and win._settings_page is None
    message = win.statusBar().currentMessage()
    assert "无法打开“设置”" in message and "PermissionError" in message
    assert "private" not in message and ":\\" not in message
    assert win.navigate_to("settings") and win._settings_page is not None  # 可重试


def test_unintegrated_options_and_private_paths_are_absent(workspace, tmp_path):
    make, _ = workspace
    win = make()
    page = _open(win, QApplication.instance())
    text = _texts(page) + " " + " ".join(b.text() for b in page.findChildren(QPushButton))
    for word in ("备份", "缓存", "MinerU", "TEI"):
        assert word not in text
    assert "依赖声明" in text and "版本：v" in text
    for label in page.findChildren(QLabel):
        assert ":\\" not in label.text() and str(tmp_path) not in label.text()


def test_about_link_opens_about_page_without_checking(workspace):
    make, _ = workspace
    win = make()
    page = _open(win, QApplication.instance())
    page.btn_about.click()
    assert win._current_tool_id == "about" and win._about_tab is not None
    assert not win._navigation._settings.isChecked()
    assert not win._update_worker.isRunning()


def test_keyboard_saves_with_space_on_focused_button(workspace):
    make, _ = workspace
    win = make()
    page = _open(win, QApplication.instance())
    _fill(page, "http://127.0.0.1:8000/v1")
    page.btn_save.setFocus()
    QTest.keyClick(page.btn_save, Qt.Key.Key_Space)
    assert settings.get(SETTINGS_KEY)["model"] == "local-model"
    assert "已保存" in page.lbl_save.text()


# --- 连接测试：显式触发、后台执行、生命周期 ---


def test_connection_test_success_sends_only_models_request(workspace, endpoint):
    make, names = workspace
    url, state = endpoint
    win = make()
    page = _open(win, QApplication.instance())
    _fill(page, url, env="MY_TOKEN")
    assert page.btn_test.isEnabled() and names == []
    page.btn_test.click()
    assert _pump(QApplication.instance(), lambda: page._worker is None)
    assert "连接成功" in page.lbl_test.text() and page.btn_cancel_test.isHidden()
    method, path, headers, body = state["requests"][0]
    assert (method, path, body) == ("GET", "/v1/models", b"")
    assert headers["Authorization"] == f"Bearer {SECRET}"
    assert set(names) == {"MY_TOKEN"}  # 只在显式测试时才解析凭据
    assert SECRET not in page.lbl_test.text()
    assert settings.get(SETTINGS_KEY) is None  # 测试不等于保存


def test_connection_test_reports_auth_failure_and_keeps_tools_usable(workspace, endpoint):
    make, _ = workspace
    url, state = endpoint
    state["models"] = (401, b"SECRET-BODY", 0)
    win = make()
    page = _open(win, QApplication.instance())
    _fill(page, url)
    page.btn_test.click()
    assert _pump(QApplication.instance(), lambda: page._worker is None)
    assert "凭据" in page.lbl_test.text() and "本地工具不受影响" in page.lbl_test.text()
    assert SECRET not in page.lbl_test.text()
    assert not win._business_actions_blocked()
    assert win.navigate_to("rename") and win._current_tool_id == "rename"


def test_connection_test_timeout_returns_promptly_and_tools_work(workspace, endpoint):
    make, _ = workspace
    url, state = endpoint
    state["models"] = (200, b'{"data": []}', 3.0)
    win = make()
    page = _open(win, QApplication.instance())
    _fill(page, url, timeout=1.0)
    started = time.monotonic()
    page.btn_test.click()
    assert _pump(QApplication.instance(), lambda: page._worker is None, timeout=6)
    assert "超时" in page.lbl_test.text() and time.monotonic() - started < 4
    assert page.btn_test.isEnabled()
    assert win.navigate_to("rename")


def test_cancel_discards_queued_success_and_restores_buttons(workspace, endpoint):
    make, _ = workspace
    url, _ = endpoint
    win = make()
    page = _open(win, QApplication.instance())
    _fill(page, url)
    page.btn_test.click()
    assert not page.btn_test.isEnabled() and not page.btn_cancel_test.isHidden()
    page.btn_cancel_test.click()  # 成功结果可能已在队列里，也不得回显
    assert _pump(QApplication.instance(), lambda: page._worker is None)
    assert page.lbl_test.text() == "已取消。"
    assert page.btn_cancel_test.isHidden() and page.btn_test.isEnabled()
    page.btn_test.click()  # 按钮恢复后可再次测试
    assert _pump(QApplication.instance(), lambda: page._worker is None)
    assert "连接成功" in page.lbl_test.text()


@pytest.mark.parametrize(
    "change",
    [
        lambda page: page.edit_endpoint.setText("http://127.0.0.1:9/v1"),
        lambda page: page.edit_model.setText("other-model"),
        lambda page: page.chk_enable.setChecked(False),
        lambda page: page.chk_plain_http.setChecked(False),
        lambda page: page.spin_timeout.setValue(45.0),
        lambda page: page.edit_credential_env.setText("OTHER_TOKEN"),
    ],
)
def test_form_change_invalidates_running_or_displayed_result(workspace, endpoint, change):
    make, _ = workspace
    url, state = endpoint
    state["models"] = (200, b'{"data": []}', 1.5)
    win = make()
    page = _open(win, QApplication.instance())
    _fill(page, url)
    page.btn_test.click()
    change(page)  # 在途测试：请求停止，迟到的成功结果作废
    assert "配置已更改" in page.lbl_test.text()
    assert _pump(QApplication.instance(), lambda: page._worker is None)
    assert page.lbl_test.text() == sp._STALE and page.btn_cancel_test.isHidden()
    try:
        expected = page._collect()[0].enabled
    except ValueError:
        expected = False
    assert page.btn_test.isEnabled() == expected  # 按钮按当前表单恢复
    state["models"] = (200, b'{"data": []}', 0)
    _fill(page, url)
    page.btn_test.click()
    assert _pump(QApplication.instance(), lambda: page._worker is None)
    assert "连接成功" in page.lbl_test.text()
    change(page)  # 已展示的结果：改动后立即失效
    assert page.lbl_test.text() == sp._STALE


def test_cancel_stops_test_without_retry_and_recovers_buttons(workspace, endpoint):
    make, _ = workspace
    url, state = endpoint
    state["models"] = (200, b'{"data": []}', 1.5)
    win = make()
    page = _open(win, QApplication.instance())
    _fill(page, url)
    page.btn_test.click()
    assert page._worker is not None and not page.btn_cancel_test.isHidden()
    assert not page.btn_test.isEnabled() and win.isVisible()  # 异步：界面未阻塞
    page.btn_cancel_test.click()
    assert _pump(QApplication.instance(), lambda: page._worker is None)
    assert "已取消" in page.lbl_test.text()
    assert page.btn_cancel_test.isHidden() and page.btn_test.isEnabled()
    assert len(state["requests"]) <= 1


def test_leaving_page_cancels_in_flight_test_and_discards_stale_result(workspace, endpoint):
    make, _ = workspace
    url, state = endpoint
    state["models"] = (200, b'{"data": []}', 1.5)
    win = make()
    page = _open(win, QApplication.instance())
    _fill(page, url)
    page.btn_test.click()
    assert win.navigate_to(None)
    status = page.lbl_test.text()
    assert "已离开" in status
    page = _open(win, QApplication.instance())
    assert _pump(QApplication.instance(), lambda: page._worker is None)
    assert page.lbl_test.text() == status  # 过时结果不回显
    assert page.btn_test.isEnabled()


def test_closing_window_waits_for_in_flight_test_then_finishes(workspace, endpoint, monkeypatch):
    make, _ = workspace
    url, _ = endpoint
    ready, resume = threading.Event(), threading.Event()
    connect = sp.test_connection

    def hold_result(*args, **kwargs):
        result = connect(*args, **kwargs)
        if result.ok:
            ready.set()
        resume.wait(10)
        return result

    # 让真实请求完成，但在线程回传前关闭。只延迟服务器响应不能阻止客户端取消退出。
    monkeypatch.setattr(sp, "test_connection", hold_result)
    win = make()
    page = _open(win, QApplication.instance())
    _fill(page, url)
    page.btn_test.click()
    worker = page._worker
    assert worker is not None
    try:
        assert ready.wait(5)
        win.close()
        assert win.isVisible() and not win._close_finished
        assert worker in win._closing_workers and worker.isRunning()
        assert worker._cancel.is_set()
    finally:
        resume.set()
    assert _pump(QApplication.instance(), lambda: win._close_finished, timeout=8)
    assert page._closed and not page.btn_test.isEnabled() and not page.save()
    assert "连接成功" not in page.lbl_test.text()


def test_close_after_connection_thread_exits_before_signal_delivery(workspace, endpoint):
    make, _ = workspace
    url, _ = endpoint
    win = make()
    page = _open(win, QApplication.instance())
    _fill(page, url)
    page.btn_test.click()
    worker = page._worker
    assert worker.wait(5_000)
    assert page._worker is worker  # finished 仍在 GUI 事件队列中
    win.close()
    assert worker not in win._closing_workers
    assert _pump(QApplication.instance(), lambda: win._close_finished and page._worker is None)
    assert not win.isVisible() and "连接成功" not in page.lbl_test.text()
