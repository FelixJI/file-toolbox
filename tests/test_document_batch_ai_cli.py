"""#192 CLI：离线预览 → 确认后单次发送 → 原始建议文件；离线导出沿用已采纳字段。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from typer.testing import CliRunner

from file_toolbox.cli import main as cli_main
from file_toolbox.core.document_ai import RequestCancelled
from file_toolbox.core.document_batch import (
    PUBLISH_DIR,
    AcceptedField,
    DecisionGroup,
    ReviewDecisions,
    ReviewSession,
    RootMap,
    SourceRef,
    draft_decisions,
    write_decisions,
)

runner = CliRunner()

TEXT = (
    "甲项目采购合同\n项目：甲项目\n文件编号：REF-123\n版本：V1\n签订日期：2023年5月\n"
    "甲方：某某公司\n2023年5月10日\n"
)
FILES = {
    "甲项目_2023_REF-123_V1.txt": TEXT,
    "乙项目_2024_REF-222_V2.txt": "乙项目服务协议\n编号：REF-222\n",
}
CONTRACT = SourceRef("r", "甲项目_2023_REF-123_V1.txt")


def _tree(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)).replace("\\", "/"): path.read_text("utf-8")
        for path in root.rglob("*")
        if path.is_file()
    }


def _write(root: Path, mapping: dict[str, str]) -> None:
    for name, body in mapping.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")


def _service(tmp_path: Path, endpoint: str) -> Path:
    path = tmp_path / "ai.json"
    path.write_text(
        json.dumps(
            {
                "enabled": True,
                "endpoint": endpoint,
                "model": "fake-model",
                "allow_plain_http": True,
                "timeout_seconds": 5.0,
            }
        ),
        encoding="utf-8",
    )
    return path


def _request_suggestions(body: dict[str, object]) -> dict[str, object]:
    """按请求里的 item 顺序回一份合法响应：编号引用“文件编号”所在证据块。"""
    items = body["messages"][1]["content"]
    material = json.loads(items)
    suggestions = []
    for item in material["items"]:
        cited = next(
            (
                evidence["evidence_id"]
                for evidence in material["evidence"]
                if evidence["evidence_id"].startswith(item["item_id"])
                and "编号" in evidence["text"]
            ),
            None,
        )
        number = (
            "REF-123"
            if "REF-123" in json.dumps(material["evidence"], ensure_ascii=False)
            else "REF-222"
        )
        suggestions.append(
            {
                "item_id": item["item_id"],
                "evidence_ids": [cited] if cited else [],
                "category": None,
                "project": None,
                "year": None,
                "document_number": number,
                "version": None,
                "name": None,
                "target_dir": None,
                "pending": [],
                "field_evidence": {
                    "category": [],
                    "project": [],
                    "year": [],
                    "document_number": [cited] if cited else [],
                    "version": [],
                    "name": [],
                    "target_dir": [],
                },
            }
        )
    content = json.dumps({"suggestions": suggestions}, ensure_ascii=False)
    message = {"finish_reason": "stop", "message": {"content": content}}
    return {"choices": [message]}


class _Server:
    def __init__(self, reply=_request_suggestions):
        self.requests: list[dict[str, object]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length))
                outer.requests.append(body)
                payload = json.dumps(reply(body), ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _preview_args(tmp_path: Path, src: Path, endpoint: str, *extra: str) -> list[str]:
    config = _service(tmp_path, endpoint)
    return [
        "document-batch",
        "--root",
        f"r={src}",
        "--ai-config",
        str(config),
        "--ai-select",
        "r:甲项目_2023_REF-123_V1.txt",
        "--ai-preview",
        str(tmp_path / "preview.json"),
        *extra,
    ]


def _preview(tmp_path: Path, src: Path, endpoint: str, *extra: str) -> Path:
    result = runner.invoke(cli_main.app, _preview_args(tmp_path, src, endpoint, "--yes", *extra))
    assert result.exit_code == 0, result.output
    return tmp_path / "preview.json"


# ------------------------------------------------------------------ 离线预览


def test_preview_is_offline_dry_run_by_default_and_shows_actual_range(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _write(src, FILES)
    baseline = _tree(tmp_path)
    # 端口 9 不可达：预览阶段不联网也能完成；缺省只读，不写任何文件
    result = runner.invoke(cli_main.app, _preview_args(tmp_path, src, "http://127.0.0.1:9/v1"))
    assert result.exit_code == 0, result.output
    assert "标题（1 块" in result.output and "加 --yes 才写入" in result.output
    assert "签订日期" not in result.output  # 只读模式不把正文片段打到终端
    assert {p.name for p in tmp_path.glob("*")} == {"src", "ai.json"}
    # 加 --yes 才写入预览文件；其余文件不变
    preview = _preview(tmp_path, src, "http://127.0.0.1:9/v1")
    raw = json.loads(preview.read_text("utf-8"))
    assert raw["type"] == "document_ai_preview"
    assert raw["selection"] == [{"root_id": "r", "relative_path": CONTRACT.relative_path}]
    assert "REF-123" in raw["target"]["body_json"]
    assert any("标题（1 块" in line for line in raw["describe"])
    after = _tree(tmp_path)
    assert set(after) - set(baseline) == {"preview.json", "ai.json"}
    for name in baseline:
        assert after[name] == baseline[name]
    # 已有文件不覆盖
    preview.write_text("keep", encoding="utf-8")
    again = runner.invoke(
        cli_main.app, _preview_args(tmp_path, src, "http://127.0.0.1:9/v1", "--yes")
    )
    assert again.exit_code == 1 and preview.read_text("utf-8") == "keep"


def test_preview_rejects_missing_explicit_inputs(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _write(src, FILES)
    config = _service(tmp_path, "http://127.0.0.1:9/v1")
    cases = [
        (["--ai-select", "r:a.txt", "--ai-preview", str(tmp_path / "p.json")], "--ai-config"),
        (
            ["--ai-config", str(config), "--ai-preview", str(tmp_path / "p.json")],
            "--ai-select",
        ),
        (["--ai-config", str(config), "--ai-select", "r:a.txt"], "--ai-preview"),
        (
            [
                "--ai-config",
                str(config),
                "--ai-select",
                "r:a.txt",
                "--ai-preview",
                "p.json",
                "--ai-send",
                "q.json",
            ],
            "只能指定一个",
        ),
        (
            ["--ai-config", str(config), "--ai-select", "r:a.txt", "--ai-send", "q.json"],
            "--ai-output",
        ),
        (
            [
                "--ai-config",
                str(config),
                "--ai-select",
                "r:a.txt",
                "--ai-send",
                "q.json",
                "--ai-output",
                "s.json",
            ],
            "不能再指定 --ai-select",
        ),
        (
            [
                "--ai-config",
                str(config),
                "--ai-select",
                "r:a.txt",
                "--ai-preview",
                "p.json",
                "--ai-mode",
                "all",
            ],
            "--ai-mode 须为",
        ),
    ]
    for options, reason in cases:
        result = runner.invoke(cli_main.app, ["document-batch", "--root", f"r={src}", *options])
        assert result.exit_code == 1 and reason in result.output, (options, result.output)
    assert {p.name for p in tmp_path.glob("*.json")} == {"ai.json"}


def test_disabled_service_refuses_preview(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _write(src, FILES)
    config = tmp_path / "ai.json"
    config.write_text(
        json.dumps({"enabled": False, "endpoint": "http://127.0.0.1:9/v1", "model": "m"}),
        encoding="utf-8",
    )
    result = runner.invoke(
        cli_main.app,
        [
            "document-batch",
            "--root",
            f"r={src}",
            "--ai-config",
            str(config),
            "--ai-select",
            "r:甲项目_2023_REF-123_V1.txt",
            "--ai-preview",
            str(tmp_path / "p.json"),
        ],
    )
    assert result.exit_code == 1 and "未启用" in result.output
    assert not (tmp_path / "p.json").exists()


def test_empty_mode_requests_only_missing_fields_in_preview(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _write(src, FILES)
    rules = tmp_path / "rules.json"
    rules.write_text(
        json.dumps(
            {
                "rules": [
                    {
                        "id": "names",
                        "target": "filename",
                        "pattern": "(?P<project>.+?)_(?P<year>\\d{4})_",
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    preview = _preview(
        tmp_path, src, "http://127.0.0.1:9/v1", "--rules", str(rules), "--ai-mode", "empty"
    )
    body = json.loads(json.loads(preview.read_text("utf-8"))["target"]["body_json"])
    material = json.loads(body["messages"][1]["content"])
    requested = material["items"][0]["fields"]["requested_fields"].split(",")
    assert "project" not in requested and "year" not in requested
    assert {"document_number", "version", "name", "target_dir", "category"} <= set(requested)


# ------------------------------------------------------------------ 发送


def _send_args(tmp_path: Path, src: Path, preview: Path, out: Path, *extra: str) -> list[str]:
    return [
        "document-batch",
        "--root",
        f"r={src}",
        "--ai-config",
        str(tmp_path / "ai.json"),
        "--ai-send",
        str(preview),
        "--ai-output",
        str(out),
        *extra,
    ]


def test_send_needs_yes_and_matching_preview_then_sends_once(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _write(src, FILES)
    server = _Server()
    try:
        preview = _preview(tmp_path, src, server.url)
        out = tmp_path / "suggestions.json"
        # 预览文件是发送授权，但缺省仍只读：校验一致、不发请求、不写文件
        dry = runner.invoke(cli_main.app, _send_args(tmp_path, src, preview, out))
        assert dry.exit_code == 0, dry.output
        assert "与预览一致" in dry.output and "加 --yes 才发送" in dry.output
        assert not server.requests and not out.exists()
        # --yes 只控制写入与是否真的发送；与 --ai-send 独立，两者齐备才发一次
        result = runner.invoke(cli_main.app, _send_args(tmp_path, src, preview, out, "--yes"))
        assert result.exit_code == 0, result.output
        assert len(server.requests) == 1
        assert "文件编号［可采纳］" in result.output and "证据 d1-b" in result.output
        saved = json.loads(out.read_text("utf-8"))
        assert saved["type"] == "document_ai_suggestions"
        assert saved["items"][0]["fields"]["document_number"]["state"] == "valid"
        # 预览被改动 → 与重建结果不一致 → 即使带 --yes 也拒绝，不再发请求
        tampered = json.loads(preview.read_text("utf-8"))
        tampered["target"]["body_json"] = tampered["target"]["body_json"].replace(
            "REF-123", "REF-999"
        )
        (tmp_path / "tampered.json").write_text(
            json.dumps(tampered, ensure_ascii=False), encoding="utf-8"
        )
        again = runner.invoke(
            cli_main.app,
            _send_args(tmp_path, src, tmp_path / "tampered.json", tmp_path / "again.json", "--yes"),
        )
        assert again.exit_code == 1 and "与已确认的预览不一致" in again.output
        assert len(server.requests) == 1 and not (tmp_path / "again.json").exists()
        # 文件变化后同样拒绝：重建的内容不再等于预览
        (src / CONTRACT.relative_path).write_text(TEXT + "追加一行\n", encoding="utf-8")
        changed = runner.invoke(
            cli_main.app,
            _send_args(tmp_path, src, preview, tmp_path / "third.json", "--yes"),
        )
        assert changed.exit_code == 1 and "与已确认的预览不一致" in changed.output
        assert len(server.requests) == 1 and not (tmp_path / "third.json").exists()
    finally:
        server.close()


def test_send_reports_duplicate_suggestions_and_cancellation_cleanly(
    tmp_path: Path, monkeypatch
) -> None:
    """同一条目两条建议：整份拒绝且无堆栈；请求期间取消：按取消结束，不是错误。"""
    src = tmp_path / "src"
    _write(src, FILES)

    def doubled(body):
        payload = _request_suggestions(body)
        content = json.loads(payload["choices"][0]["message"]["content"])
        content["suggestions"] *= 2
        payload["choices"][0]["message"]["content"] = json.dumps(content, ensure_ascii=False)
        return payload

    server = _Server(doubled)
    try:
        preview = _preview(tmp_path, src, server.url)
        out = tmp_path / "dup.json"
        result = runner.invoke(cli_main.app, _send_args(tmp_path, src, preview, out, "--yes"))
        assert result.exit_code == 1 and "出现了两条建议" in result.output
        assert "Traceback" not in result.output and not out.exists()

        def cancelled(*args, **kwargs):
            raise RequestCancelled()

        monkeypatch.setattr("file_toolbox.cli.document_batch_ai.request_checked", cancelled)
        result = runner.invoke(
            cli_main.app, _send_args(tmp_path, src, preview, tmp_path / "c.json", "--yes")
        )
        assert result.exit_code == 1 and "文档批量操作已取消" in result.output
        assert "错误" not in result.output and not (tmp_path / "c.json").exists()
    finally:
        server.close()


# ------------------------------------------------------------------ 离线导出沿用采纳字段


def test_offline_export_applies_accepted_fields_from_decisions(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _write(src, FILES)
    roots = RootMap({"r": src})
    report = ReviewSession().build(roots)
    digest = next(doc.scan.sha256 for doc in report.documents if doc.scan.source == CONTRACT)
    assert digest is not None
    groups = tuple(
        DecisionGroup(group.members, "reviewed", group.members[0])
        for group in draft_decisions(report).groups
    )
    accepted = (
        AcceptedField(CONTRACT, "category", "合同", digest, "fake-model"),
        AcceptedField(CONTRACT, "name", "采购合同_REF-123.txt", digest, "fake-model"),
    )
    decisions = tmp_path / "decisions.json"
    write_decisions(decisions, report, ReviewDecisions(report.binding, groups, (), accepted))
    export_dir = tmp_path / "export"
    result = runner.invoke(
        cli_main.app,
        [
            "document-batch",
            "--root",
            f"r={src}",
            "--review",
            "--decisions",
            str(decisions),
            "--export-dir",
            str(export_dir),
            "--yes",
        ],
    )
    assert result.exit_code == 0, result.output
    assert (export_dir / PUBLISH_DIR / "合同" / "采购合同_REF-123.txt").is_file()
    assert not (export_dir / PUBLISH_DIR / "未分类" / "甲项目_2023_REF-123_V1.txt").exists()
    # 旧版决定文件（无 ai_fields）照常导出
    legacy = json.loads(decisions.read_text("utf-8"))
    legacy.pop("ai_fields")
    (tmp_path / "legacy.json").write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
    result = runner.invoke(
        cli_main.app,
        [
            "document-batch",
            "--root",
            f"r={src}",
            "--review",
            "--decisions",
            str(tmp_path / "legacy.json"),
            "--export-dir",
            str(tmp_path / "export2"),
            "--yes",
        ],
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "export2" / PUBLISH_DIR / "未分类" / "甲项目_2023_REF-123_V1.txt").is_file()
