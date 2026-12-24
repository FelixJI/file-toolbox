"""真实 Velopack + 本机无响应连接，验证取消不依赖进度回调。"""

import socket
from functools import partial
from threading import Event, Thread
from unittest.mock import patch

import pytest
import velopack

from file_toolbox.updater import download
from file_toolbox.updater.coordinator import UpdateRequest
from file_toolbox.updater.models import UpdateApplyStatus
from file_toolbox.updater.velopack_adapter import VelopackUpdateCoordinator


def _locator(root):
    manifest = root / "sq.version"
    manifest.write_text(
        "<package><metadata><id>Test</id><version>1.0.0</version><title>Test</title>"
        "<authors>Test</authors><mainExe>test.exe</mainExe><channel>win</channel>"
        "</metadata></package>"
    )
    exe = root / "Update.exe"
    exe.touch()
    return velopack.VelopackLocatorConfig(root, exe, root, manifest, root, True)


def _with_layout(root, *args):
    factory = partial(velopack.UpdateManager, locator=_locator(root))
    with patch.object(velopack, "UpdateManager", factory):
        download._download_in_child(*args)


def test_cancel_without_progress(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(download, "_download_in_child", partial(_with_layout, tmp_path))
    request = UpdateRequest()
    done = Event()
    results = []
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(10)
        source = f"http://127.0.0.1:{server.getsockname()[1]}/"
        manager = velopack.UpdateManager(
            velopack.HttpSource(source, velopack.HttpOptions([], 8000)),
            velopack.UpdateOptions(False, -1, "win"),
            _locator(tmp_path),
        )
        asset = velopack.VelopackAsset(
            "Test", "2.0.0", "Full", "Test-2.0.0-full.nupkg", "", "", 1000, "", ""
        )
        service = VelopackUpdateCoordinator(feed_candidates=(source,))
        service._accept(manager, velopack.UpdateInfo(asset, [], False), source)

        def run():
            results.append(service.download_and_apply(request=request))
            done.set()

        thread = Thread(target=run)
        thread.start()
        try:
            conn, _ = server.accept()
            with conn:
                assert request.cancel()
                assert done.wait(2), "连接无响应时取消必须自行结束"
                assert results[0].status is UpdateApplyStatus.CANCELLED
                assert not request.applying
        finally:
            thread.join(10)


def _simulate_download(output, source, *args):
    if source == "crash":
        return
    if source == "stall":
        Event().wait(15)
        return

    class Manager:
        def download_updates(self, update, report):
            assert update.BaseRelease.Version == "1.0.0"
            assert update.DeltasToTarget[0].FileName == "delta.nupkg"
            assert update.TargetFullRelease.Version == "2.0.0"
            report(50)
            if source == "failure":
                raise OSError("disk full")
            report(100)

    with patch.object(velopack, "UpdateManager", return_value=Manager()):
        download._download_in_child(output, "https://unused.invalid/", *args)


@pytest.mark.parametrize("outcome", ["success", "failure", "crash", "stall"])
def test_download_process_outcome(monkeypatch, outcome):
    def asset(version, kind, name):
        return velopack.VelopackAsset("Test", version, kind, name, "", "", 1000, "", "")

    update = velopack.UpdateInfo(
        asset("2.0.0", "Full", "full.nupkg"),
        [asset("2.0.0", "Delta", "delta.nupkg")],
        False,
        asset("1.0.0", "Full", "base.nupkg"),
    )
    monkeypatch.setattr(download, "_download_in_child", _simulate_download)
    progress = []
    if outcome == "success":
        download.download_update(outcome, update, UpdateRequest(), progress.append)
        assert progress == [50, 100]
    elif outcome == "stall":
        monkeypatch.setattr(download, "_STALL_SECONDS", 0.5)
        with pytest.raises(TimeoutError, match="无进度"):
            download.download_update(outcome, update, UpdateRequest(), progress.append)
    else:
        with pytest.raises(RuntimeError, match="disk full" if outcome == "failure" else "异常退出"):
            download.download_update(outcome, update, UpdateRequest(), progress.append)
