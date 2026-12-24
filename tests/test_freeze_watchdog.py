"""FreezeWatchdog/_StallMonitor 的单元测试(注入假时钟与假转储器,不制造真冻结)。"""

import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("PySide6.QtCore")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QTimer
from PySide6.QtWidgets import QApplication

from file_toolbox.gui.freeze_watchdog import FreezeWatchdog, _StallMonitor


class _FakeClock:
    """可手动推进的单调时钟。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _make_monitor(tmp_path: Path, clock: _FakeClock, dumps: list) -> _StallMonitor:
    return _StallMonitor(
        tmp_path / "watch.log",
        threshold_s=10.0,
        clock=clock,
        dumper=lambda **kw: dumps.append(kw),
    )


def test_fresh_heartbeat_never_dumps(tmp_path: Path):
    clock, dumps = _FakeClock(), []
    m = _make_monitor(tmp_path, clock, dumps)
    for _ in range(5):
        clock.advance(2.0)
        m.beat()
        m.check()
    assert dumps == []
    assert not (tmp_path / "watch.log").exists()


def test_check_below_threshold_no_dump(tmp_path: Path):
    clock, dumps = _FakeClock(), []
    m = _make_monitor(tmp_path, clock, dumps)
    clock.advance(9.9)
    m.check()
    assert dumps == []


def test_stall_dumps_once_per_episode(tmp_path: Path):
    clock, dumps = _FakeClock(), []
    m = _make_monitor(tmp_path, clock, dumps)
    clock.advance(10.1)
    m.check()  # 超阈值 → 转储
    m.check()  # 同一冻结周期不重复
    assert len(dumps) == 1
    content = (tmp_path / "watch.log").read_text(encoding="utf-8")
    assert "GUI 主线程疑似冻结" in content
    assert "冻结线程栈转储结束" in content


def test_recovery_records_duration_and_rearms(tmp_path: Path):
    clock, dumps = _FakeClock(), []
    m = _make_monitor(tmp_path, clock, dumps)
    clock.advance(10.5)
    m.check()
    clock.advance(4.5)  # 冻结共 15s 后恢复
    m.beat()
    content = (tmp_path / "watch.log").read_text(encoding="utf-8")
    assert "恢复响应" in content
    assert "15.0s" in content
    # 恢复后进入新的冻结周期 → 再次转储
    clock.advance(10.5)
    m.check()
    assert len(dumps) == 2


def test_dump_failure_swallowed(tmp_path: Path):
    clock = _FakeClock()

    def bad_dumper(**kw) -> None:
        raise RuntimeError("boom")

    m = _StallMonitor(tmp_path / "watch.log", threshold_s=10.0, clock=clock, dumper=bad_dumper)
    clock.advance(10.1)
    m.check()  # 不应抛
    clock.advance(1.0)
    m.beat()  # 恢复路径同样不抛
    log = tmp_path / "watch.log"
    content = log.read_text(encoding="utf-8") if log.exists() else ""
    # 开始标记先落盘(冻结事实留痕),转储器抛错被吞 → 无结束标记,恢复标记仍在
    assert "GUI 主线程疑似冻结" in content
    assert "冻结线程栈转储结束" not in content
    assert "恢复响应" in content


def _watchers():
    return {t for t in threading.enumerate() if t.name == "freeze-watchdog"}


def _timers(app):
    return {timer for timer in app.findChildren(QTimer) if timer.parent() is app}


def _active_timers(app):
    return {timer for timer in _timers(app) if timer.isActive()}


def test_watchdog_start_feeds_heartbeat_via_timer(app, tmp_path: Path):
    wd = FreezeWatchdog(tmp_path / "watch.log", threshold_s=3600.0, heartbeat_interval_s=0.01)
    initial = _watchers()
    timers = _timers(app)
    wd.start(app)
    try:
        (worker,) = _watchers() - initial
        (heartbeat,) = _active_timers(app) - timers
        destroyed = []
        heartbeat.destroyed.connect(lambda: destroyed.append("heartbeat"))
        before = wd.monitor._last_beat
        for _ in range(30):
            app.processEvents()
            time.sleep(0.005)
        assert wd.monitor._last_beat > before
        other = QObject(app)
        other.destroyed.connect(lambda: destroyed.append("other"))
        other.deleteLater()
    finally:
        wd.stop()
    worker.join(timeout=1)
    assert not worker.is_alive()
    assert destroyed == ["heartbeat"]
    assert not _timers(app) - timers
    QCoreApplication.sendPostedEvents(other, QEvent.Type.DeferredDelete)
    assert destroyed == ["heartbeat", "other"]
    at_stop = wd.monitor._last_beat
    time.sleep(0.025)
    app.processEvents()
    assert wd.monitor._last_beat == at_stop


@pytest.mark.parametrize("mode", ["secondary", "selftest", "error", "window"])
def test_gui_session_releases_watchdog(app, tmp_path, monkeypatch, mode):
    from unittest.mock import MagicMock

    from file_toolbox.gui import main_window
    from file_toolbox.gui.single_instance import SingleInstanceGuard

    initial = _watchers()
    timers = _timers(app)
    started = []

    def active():
        (worker,) = _watchers() - initial
        assert _active_timers(app) - timers
        started.append(worker)
        return 17

    def driver(qapp):
        assert qapp is app
        code = active()
        if mode == "error":
            raise ValueError("driver failed")
        return code

    def acquire(self):
        if mode == "secondary":
            active()
            return False
        return True

    monkeypatch.setattr(main_window, "configure_logging", lambda *, mode: tmp_path / "log")
    monkeypatch.setattr(SingleInstanceGuard, "acquire", acquire)
    monkeypatch.setattr(main_window, "MainWindow", MagicMock)
    monkeypatch.setattr(app, "exec", active)
    for _ in range(2):
        if mode == "secondary":
            main_window.run_gui()
        elif mode == "error":
            with pytest.raises(ValueError, match="driver failed"):
                main_window.run_gui(selftest_driver=driver)
        else:
            with pytest.raises(SystemExit) as exc:
                main_window.run_gui(selftest_driver=driver if mode == "selftest" else None)
            assert exc.value.code == 17
        started.pop().join(timeout=1)
        assert not _watchers() - initial
        assert not _timers(app) - timers


def test_watchdog_parent_destroyed_before_stop(app, tmp_path):
    parent = QObject()
    wd = FreezeWatchdog(tmp_path / "watch.log")
    initial = _watchers()
    wd.start(parent)
    (worker,) = _watchers() - initial
    parent.deleteLater()
    QCoreApplication.sendPostedEvents(parent, QEvent.Type.DeferredDelete)
    worker.join(timeout=1)
    assert not worker.is_alive()
    wd.stop()


def test_stop_does_not_wait_for_busy_watcher(app, tmp_path, monkeypatch):
    from file_toolbox.gui import freeze_watchdog

    entered, release = threading.Event(), threading.Event()
    checks = []

    def busy():
        entered.set()
        checks.append(release.wait(3))

    wd = FreezeWatchdog(tmp_path / "watch.log")
    monkeypatch.setattr(freeze_watchdog, "CHECK_INTERVAL_S", 0.005)
    monkeypatch.setattr(wd.monitor, "check", busy)
    initial = _watchers()
    wd.start(app)
    (worker,) = _watchers() - initial
    try:
        assert entered.wait(1)
        wd.stop()
        wd.stop()
    finally:
        release.set()
        worker.join(timeout=1)
    assert not worker.is_alive()
    assert checks == [True]


def test_stop_during_stall_check_does_not_start_late_dump(app, tmp_path, monkeypatch):
    from file_toolbox.gui import freeze_watchdog

    sampling, resume = threading.Event(), threading.Event()
    wd = FreezeWatchdog(tmp_path / "watch.log", threshold_s=10.0)
    dumps = []

    def delayed_clock():
        # 模拟等待已超时，监视线程采样期间会话结束，恢复时已经跨过冻结阈值。
        sampling.set()
        resume.wait(3)
        return wd.monitor._last_beat + 11.0

    monkeypatch.setattr(freeze_watchdog, "CHECK_INTERVAL_S", 0.005)
    monkeypatch.setattr(wd.monitor, "_clock", delayed_clock)
    monkeypatch.setattr(wd.monitor, "_dump", dumps.append)
    initial = _watchers()
    wd.start(app)
    (worker,) = _watchers() - initial
    try:
        assert sampling.wait(1)
        wd.stop()
    finally:
        resume.set()
        worker.join(timeout=1)
    assert not worker.is_alive()
    assert dumps == []
