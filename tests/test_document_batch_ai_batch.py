"""#194 字段批次：按文件一个请求，限额随预览确认，缓存可重建，只重跑失败项。"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_document_batch_ai_cli import CONTRACT, FILES, _Server, _service, _write, runner

from file_toolbox.cli import main as cli_main
from file_toolbox.cli.document_batch_ai import _interruptible
from file_toolbox.core.document_ai import BatchLimits, ServiceConfig, SuggestionCache
from file_toolbox.core.document_ai import batch_cache as cache_module
from file_toolbox.core.document_batch import (
    DocumentSuggestion,
    ExportConfig,
    FieldBatchOutcome,
    FieldBatchResult,
    FieldSuggestion,
    ReviewSession,
    RootMap,
    SourceRef,
    SuggestionSet,
    failed_sources,
    flag_shared_targets,
    load_batch_preview,
    load_batch_suggestions,
    matches_batch,
    plan_field_batch,
    read_batch_statuses,
    run_field_batch,
    write_batch_preview,
    write_batch_suggestions,
)

OTHER = SourceRef("r", "乙项目_2024_REF-222_V2.txt")
OTHER_ARG = f"{OTHER.root_id}:{OTHER.relative_path}"


def _same_target(body: dict[str, object]) -> dict[str, object]:
    """两个文件都建议同一个目标子目录，用来验证跨项同名校验。"""
    from test_document_batch_ai_cli import _request_suggestions

    reply = _request_suggestions(body)
    content = json.loads(reply["choices"][0]["message"]["content"])
    material = json.loads(body["messages"][1]["content"])
    for one in content["suggestions"]:
        one["target_dir"] = "采购"
        one["field_evidence"]["target_dir"] = [
            next(
                (
                    evidence["evidence_id"]
                    for evidence in material["evidence"]
                    if evidence["evidence_id"].startswith(one["item_id"])
                    and "采购" in evidence["text"]
                ),
                one["evidence_ids"][0],
            )
        ]
    reply["choices"][0]["message"]["content"] = json.dumps(content, ensure_ascii=False)
    return reply


def _plan(src: Path, service: ServiceConfig, **limits: int) -> tuple[RootMap, object]:
    roots = RootMap({"r": src})
    report = ReviewSession().build(roots)
    batch = plan_field_batch(
        roots,
        report,
        ExportConfig(),
        [CONTRACT, OTHER],
        "selected",
        service,
        limits=BatchLimits(limits.get("workers", 1), limits.get("max_requests", 10), 0),
        cache_seconds=limits.get("cache_seconds", 0),
    )
    return roots, (report, batch)


def _service_config(server: _Server) -> ServiceConfig:
    return ServiceConfig(
        enabled=True,
        endpoint=server.url,
        model="fake-model",
        allow_plain_http=True,
        timeout_seconds=5.0,
    )


def test_preview_binds_limits_and_bodies_and_detects_changes(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _write(src, FILES)
    server = _Server()
    try:
        _, (report, batch) = _plan(
            src, _service_config(server), workers=3, max_requests=7, cache_seconds=120
        )
        lines = batch.describe()
        assert any("并发上限 3" in line for line in lines), lines
        assert any("请求预算 7" in line for line in lines), lines
        assert any("缓存" in line and "120" in line for line in lines), lines
        header = "以下为逐项实际发送内容"
        assert any(header in line for line in lines), lines
        assert sum(1 for line in lines if line.startswith("[")) == 2
        short = batch.describe(bodies=False)
        assert not any(header in line for line in short) and len(short) == len(lines) - 3
        assert batch.send_count() == 2 and not server.requests
        path = tmp_path / "preview.json"
        write_batch_preview(path, batch, lines)
        stored = load_batch_preview(path)
        assert stored.limits == BatchLimits(3, 7, 0) and stored.cache_seconds == 120
        assert matches_batch(stored, batch)
        assert not matches_batch(stored, replace(batch, cache_seconds=0))
        assert not matches_batch(stored, replace(batch, limits=BatchLimits(3, 8, 0)))
        (src / OTHER.relative_path).write_text("改写后的正文\n", encoding="utf-8")
        _, (_, rebuilt) = _plan(src, _service_config(server), workers=3, max_requests=7)
        assert not matches_batch(stored, rebuilt)
    finally:
        server.close()


def test_run_field_batch_runs_per_file_and_flags_shared_names(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _write(src, {**FILES, OTHER.relative_path: "乙项目服务协议\n编号：REF-222\n采购部门\n"})
    server = _Server(reply=_same_target)
    try:
        _, (_, batch) = _plan(src, _service_config(server))
        result = run_field_batch(batch, SuggestionCache(0))
        assert result.counts() == {
            "success": 2,
            "shared": 0,
            "hit": 0,
            "failed": 0,
            "cancelled": 0,
            "skipped": 0,
        }
        assert [
            json.loads(str(r["messages"][1]["content"]))["items"][0]["fields"]["file"]
            for r in server.requests
        ] == [
            "甲项目_2023_REF-123_V1.txt",
            "乙项目_2024_REF-222_V2.txt",
        ]
        sets = [one.suggestions for one in result.outcomes]
        assert all(one is not None for one in sets), sets
        names = [one.documents[0].field("target_dir") for one in sets]
        assert all(one.state == "valid" and one.value == "采购" for one in names), names
        assert all(one.documents[0].field("name").state == "empty" for one in sets)
        out = tmp_path / "out.json"
        write_batch_suggestions(out, batch, result)
        assert failed_sources(read_batch_statuses(out)) == frozenset()
        loaded = load_batch_suggestions(
            out, ReviewSession().build(RootMap({"r": src})), ExportConfig()
        )
        assert [source for source, _ in loaded] == [CONTRACT, OTHER]
        assert [one_set.documents[0].fields for _, one_set in loaded] == [
            one.documents[0].fields for one in sets
        ]
        for (_, one_set), one in zip(loaded, sets, strict=True):
            cited = {
                evidence_id
                for one in one_set.documents[0].fields.values()
                for evidence_id in one.evidence_ids
            }
            assert cited <= set(one_set.evidence) and set(one_set.evidence) <= set(one.evidence)
    finally:
        server.close()


class _HookServer:
    """本机假服务：``hook(序号, 请求体)`` 返回 (HTTP 状态, 响应体)；记录同时在途的请求数。"""

    def __init__(
        self, hook: Callable[[int, dict[str, object]], tuple[int, dict[str, object]]]
    ) -> None:
        self.hook = hook
        self.requests: list[dict[str, object]] = []
        self.in_flight = 0
        self.peak = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length))
                outer.requests.append(body)
                outer.in_flight += 1
                outer.peak = max(outer.peak, outer.in_flight)
                try:
                    status, payload = outer.hook(len(outer.requests), body)
                finally:
                    outer.in_flight -= 1
                raw = json.dumps(payload, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def test_workers_limit_and_bounded_retry_through_field_batch(tmp_path: Path) -> None:
    from test_document_batch_ai_cli import _request_suggestions

    src = tmp_path / "src"
    _write(src, FILES)

    def slow(number: int, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        time.sleep(0.25)
        return 200, _request_suggestions(body)

    server = _HookServer(slow)
    try:
        _, (_, serial) = _plan(src, _service_config(server), workers=1)
        assert run_field_batch(serial, SuggestionCache(0)).counts()["success"] == 2
        assert server.peak == 1
        _, (_, parallel) = _plan(src, _service_config(server), workers=2)
        assert run_field_batch(parallel, SuggestionCache(0)).counts()["success"] == 2
        assert server.peak == 2, server.peak
    finally:
        server.close()

    def flaky(number: int, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        if number == 1:
            return 503, {"error": "busy"}
        return 200, _request_suggestions(body)

    server = _HookServer(flaky)
    try:
        _, (_, batch) = _plan(src, _service_config(server), workers=1, max_requests=2)
        batch = replace(batch, limits=BatchLimits(1, 3, 1))
        result = run_field_batch(batch, SuggestionCache(0))
        assert [one.status for one in result.outcomes] == ["success", "success"], result.outcomes
        assert sorted(one.attempts for one in result.outcomes) == [1, 2]
        _, (_, strict) = _plan(src, _service_config(server), workers=1, max_requests=1)
        strict = replace(strict, limits=BatchLimits(1, 2, 0))
        result = run_field_batch(strict, SuggestionCache(0))
        assert {one.status for one in result.outcomes} <= {"success", "failed"}
        assert len(server.requests) == 5, len(server.requests)
    finally:
        server.close()


def test_flag_shared_targets_demotes_same_adoptable_name_only() -> None:
    def one_set(source: SourceRef, state: str, value: str) -> SuggestionSet:
        return SuggestionSet(
            "fake-model",
            "selected",
            "batch",
            (
                DocumentSuggestion(
                    source, None, "", {"name": FieldSuggestion("name", value, state)}, ("name",)
                ),
            ),
        )

    same = (
        one_set(CONTRACT, "valid", "甲项目_2023_REF-123_V1"),
        one_set(OTHER, "valid", "甲项目_2023_REF-123_V1"),
    )
    flagged = flag_shared_targets(same)
    assert all(
        one.documents[0].field("name").state == "pending"
        and "与其他文件的建议目标同名" in one.documents[0].field("name").reason
        for one in flagged
    )
    different = (same[0], one_set(OTHER, "valid", "乙项目_2024_REF-222_V2"))
    assert all(a is b for a, b in zip(flag_shared_targets(different), different, strict=True))
    rejected = (same[0], one_set(OTHER, "invalid", "甲项目_2023_REF-123_V1"))
    assert flag_shared_targets(rejected)[0].documents[0].field("name").state == "valid"


def test_cache_hit_expiry_and_input_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src"
    _write(src, FILES)
    server = _Server()
    try:
        _, (_, batch) = _plan(src, _service_config(server), cache_seconds=60)
        cache = SuggestionCache(60, tmp_path / "data")
        assert run_field_batch(batch, cache).counts()["success"] == 2
        assert run_field_batch(batch, cache).counts()["hit"] == 2 and len(server.requests) == 2
        monkeypatch.setattr(cache_module, "time", lambda: time.time() + 3600)
        assert run_field_batch(batch, cache).counts()["hit"] == 0 and len(server.requests) == 4
        monkeypatch.undo()
        run_field_batch(batch, cache)
        (src / OTHER.relative_path).write_text(
            "丙项目_2025_REF-333_V1.txt\n编号：REF-333\n", encoding="utf-8"
        )
        _, (_, changed) = _plan(src, _service_config(server), cache_seconds=60)
        counts = run_field_batch(changed, cache).counts()
        assert counts["hit"] == 1 and counts["success"] == 1, counts
        monkeypatch.setattr(cache_module, "time", lambda: time.time() + 7200)
        (cache.path).write_bytes(b"{not json")
        assert run_field_batch(changed, cache).counts()["hit"] == 0
    finally:
        server.close()


def test_stale_inputs_skip_and_failed_only(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _write(src, FILES)
    server = _Server()
    try:
        _, (_, batch) = _plan(src, _service_config(server))
        stale = run_field_batch(batch, SuggestionCache(0), fresh=lambda: False)
        assert {one.error for one in stale.outcomes} == {"stale"}
        assert all(one.suggestions is None for one in stale.outcomes)
        partial = run_field_batch(batch, SuggestionCache(0), skip={1})
        assert [one.status for one in partial.outcomes] == ["success", "skipped"]
        out = tmp_path / "partial.json"
        write_batch_suggestions(out, batch, partial)
        assert failed_sources(read_batch_statuses(out)) == frozenset()
        data = json.loads(out.read_text("utf8"))
        first, second = data["items"]
        first["source"], second["source"] = second["source"], first["source"]
        out.write_text(json.dumps(data), encoding="utf8")
        with pytest.raises(ValueError, match="来源"):
            load_batch_suggestions(out, ReviewSession().build(RootMap({"r": src})), ExportConfig())
    finally:
        server.close()
    outcomes = [
        FieldBatchOutcome(CONTRACT, "failed", 4, "budget", False, None),
        FieldBatchOutcome(OTHER, "cancelled", 1, None, False, None),
    ]
    assert FieldBatchResult(outcomes).failed() == frozenset({CONTRACT})
    outcomes[1] = FieldBatchOutcome(OTHER, "skipped", 0, None, False, None)
    assert FieldBatchResult(outcomes).failed() == frozenset({CONTRACT})


def test_interruptible_sets_cancel_and_keeps_result(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []

    def work(cancel: Callable[[], bool]) -> FieldBatchResult:
        while not cancel():
            time.sleep(0.005)
        seen.append(cancel())
        return FieldBatchResult([])

    real_join = threading.Thread.join
    raised = []

    def join(self, *args: object, **kwargs: object) -> None:
        if threading.current_thread() is threading.main_thread() and not raised:
            raised.append(True)
            raise KeyboardInterrupt
        return real_join(self, *args, **kwargs)

    monkeypatch.setattr(threading.Thread, "join", join)
    result, interrupted = _interruptible(work)
    assert interrupted and seen == [True] and result.counts()["success"] == 0
    result, interrupted = _interruptible(lambda cancel: FieldBatchResult([]))
    assert not interrupted


_ENDPOINT = "http://127.0.0.1:9/v1"


def _batch_args(tmp_path: Path, *extra: str, select: bool = True) -> list[str]:
    config = _service(tmp_path, _ENDPOINT)
    chosen = (
        [
            "--ai-select",
            "r:甲项目_2023_REF-123_V1.txt",
            "--ai-select",
            "r:乙项目_2024_REF-222_V2.txt",
        ]
        if select
        else []
    )
    return [
        "document-batch",
        "--root",
        f"r={tmp_path / 'src'}",
        "--ai-config",
        str(config),
        *chosen,
        *extra,
    ]


def _send_args(tmp_path: Path, preview: Path, *extra: str) -> list[str]:
    return _batch_args(tmp_path, "--ai-batch-send", str(preview), *extra, select=False)


def _preview(tmp_path: Path, *extra: str) -> Path:
    path = tmp_path / "batch.json"
    result = runner.invoke(
        cli_main.app, _batch_args(tmp_path, "--ai-batch-preview", str(path), "--yes", *extra)
    )
    assert result.exit_code == 0, result.output
    return path


def test_cli_batch_preview_send_retry_and_cache_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "src"
    _write(src, FILES)
    server = _Server()
    monkeypatch.setattr(sys.modules[__name__], "_ENDPOINT", server.url)
    cache_file = tmp_path / ".file_toolbox" / "document-ai-suggestions.json"
    try:
        preview = tmp_path / "batch.json"
        args = _batch_args(
            tmp_path,
            "--ai-batch-preview",
            str(preview),
            "--ai-workers",
            "2",
            "--ai-cache-ttl",
            "60",
        )
        result = runner.invoke(cli_main.app, args)
        assert result.exit_code == 0 and "并发上限 2" in result.output and "只读" in result.output
        assert "以下为逐项实际发送内容" not in result.output, result.output
        assert not preview.exists() and not server.requests and not cache_file.exists()
        result = runner.invoke(cli_main.app, [*args, "--yes"])
        assert result.exit_code == 0 and preview.exists() and not server.requests
        stored = load_batch_preview(preview)
        assert (
            stored.limits.workers == 2
            and stored.limits.max_requests == 2
            and stored.cache_seconds == 60
        )
        out = tmp_path / "out.json"
        result = runner.invoke(cli_main.app, _send_args(tmp_path, preview, "--ai-output", str(out)))
        assert result.exit_code == 0 and "重建内容与预览一致" in result.output, result.output
        assert (
            "以下为逐项实际发送内容" in result.output and not server.requests and not out.exists()
        )
        for invalid in (preview, tmp_path / "not-json.txt", tmp_path / "missing" / "out.json"):
            result = runner.invoke(
                cli_main.app, _send_args(tmp_path, preview, "--ai-output", str(invalid), "--yes")
            )
            assert result.exit_code == 1 and not server.requests and not cache_file.exists()
        result = runner.invoke(
            cli_main.app, _send_args(tmp_path, preview, "--ai-output", str(out), "--yes")
        )
        assert result.exit_code == 0 and len(server.requests) == 2 and out.exists(), result.output
        assert "成功 2、命中 0、失败 0、取消 0、跳过 0" in result.output
        assert read_batch_statuses(out) == {CONTRACT: "success", OTHER: "success"}
        assert cache_file.exists()
        result = runner.invoke(cli_main.app, ["document-batch", "--ai-cache-clear"])
        assert result.exit_code == 0 and "只读" in result.output and cache_file.exists()
        result = runner.invoke(cli_main.app, ["document-batch", "--ai-cache-clear", "--yes"])
        assert result.exit_code == 0 and "已清空" in result.output and not cache_file.exists()
        data = json.loads(out.read_text("utf-8"))
        data["items"][0]["status"] = "failed"
        data["items"][1]["status"] = "cancelled"
        failed = tmp_path / "failed.json"
        failed.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        again = tmp_path / "again.json"
        result = runner.invoke(
            cli_main.app,
            _send_args(
                tmp_path,
                preview,
                "--ai-retry-failed",
                str(failed),
                "--ai-output",
                str(again),
                "--yes",
            ),
        )
        assert result.exit_code == 0 and len(server.requests) == 3, result.output
        assert (
            "只重跑上次失败的 1 项" in result.output
            and "成功 1、命中 0、失败 0、取消 0、跳过 1" in result.output
        )
        assert read_batch_statuses(again) == {CONTRACT: "success", OTHER: "skipped"}
        skipped = tmp_path / "skipped.json"
        result = runner.invoke(
            cli_main.app,
            _send_args(
                tmp_path, preview, "--ai-skip", OTHER_ARG, "--ai-output", str(skipped), "--yes"
            ),
        )
        assert result.exit_code == 0 and len(server.requests) == 3, result.output
        assert read_batch_statuses(skipped) == {CONTRACT: "hit", OTHER: "skipped"}
        only = tmp_path / "only.json"
        result = runner.invoke(
            cli_main.app,
            _send_args(
                tmp_path, preview, "--ai-only", OTHER_ARG, "--ai-output", str(only), "--yes"
            ),
        )
        assert result.exit_code == 0 and len(server.requests) == 4, result.output
        assert read_batch_statuses(only) == {CONTRACT: "skipped", OTHER: "success"}
        (src / OTHER.relative_path).write_text("改写\n", encoding="utf-8")
        result = runner.invoke(
            cli_main.app,
            _send_args(tmp_path, preview, "--ai-output", str(tmp_path / "x.json"), "--yes"),
        )
        assert result.exit_code == 1 and "不一致" in result.output and len(server.requests) == 4
    finally:
        server.close()


def test_interrupted_cli_saves_outcomes_before_exit(tmp_path, monkeypatch):
    _write(tmp_path / "src", FILES)
    preview = _preview(tmp_path)
    output = tmp_path / "cancelled.json"
    interrupted = FieldBatchResult(
        tuple(FieldBatchOutcome(s, "cancelled") for s in (CONTRACT, OTHER))
    )
    monkeypatch.setattr(
        "file_toolbox.cli.document_batch_ai._interruptible", lambda work: (interrupted, True)
    )
    result = runner.invoke(
        cli_main.app, _send_args(tmp_path, preview, "--ai-output", str(output), "--yes")
    )
    assert result.exit_code == 1 and "已取消" in result.output, result.output
    assert read_batch_statuses(output) == {CONTRACT: "cancelled", OTHER: "cancelled"}


def test_cli_batch_rejects_misused_options(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _write(src, FILES)
    preview = tmp_path / "batch.json"
    result = runner.invoke(
        cli_main.app, _batch_args(tmp_path, "--ai-batch-preview", str(preview), "--yes")
    )
    assert result.exit_code == 0, result.output
    bare = ["--ai-batch-preview", str(preview), "--yes", "--ai-only", OTHER_ARG]
    result = runner.invoke(cli_main.app, _batch_args(tmp_path, *bare, select=False))
    assert result.exit_code == 1 and "只能与 --ai-batch-send" in result.output, result.output
    result = runner.invoke(
        cli_main.app, _batch_args(tmp_path, "--ai-only", OTHER_ARG, "--yes", select=False)
    )
    assert result.exit_code == 1 and "须搭配 --ai-batch-*" in result.output, result.output
    cases = [
        (["--ai-output", str(tmp_path / "o.json"), "--yes", "--ai-workers", "2"], "已随预览确认"),
        (
            [
                "--ai-output",
                str(tmp_path / "o.json"),
                "--ai-retry-failed",
                "f.json",
                "--ai-only",
                OTHER_ARG,
            ],
            "不能与",
        ),
        (
            ["--ai-output", str(tmp_path / "o.json"), "--ai-retry-failed", str(preview), "--yes"],
            "批次建议文件",
        ),
        (["--ai-cache-clear", "--ai-config", str(tmp_path / "ai.json")], "只能单独使用"),
        (["--ai-output", str(tmp_path / "o.json"), "--ai-preview", "p.json"], "只能指定一种"),
    ]
    for options, reason in cases:
        result = runner.invoke(cli_main.app, _send_args(tmp_path, preview, *options))
        assert result.exit_code == 1 and reason in result.output, (options, result.output)
