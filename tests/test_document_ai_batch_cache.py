"""离线建议复用、隐私与缓存损坏。"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from test_document_ai_client import SECRET, _good, config, scope
from test_document_ai_client import endpoint as endpoint

from file_toolbox.core.document_ai import InvalidResponse, NotAuthorized, prepare_preview
from file_toolbox.core.document_ai.batch import BatchLimits, BatchRequest, run_batch
from file_toolbox.core.document_ai.batch_cache import (
    SuggestionCache,
    suggestion_key,
    suggestion_request,
)
from file_toolbox.core.document_ai.validation import parse_response

URL = "http://127.0.0.1:11434/v1"
TEXT = "只允许本次展示的输入正文"


def _key(preview, **changes):
    kwargs = {
        "task": "fields",
        "inputs": [("scan-1", "text/1")],
        "template_version": "fields/1",
        "protocol_version": "json/1",
    }
    return suggestion_key(preview, **(kwargs | changes))


def test_confirmed_batch_reopens_successes_after_interruption(endpoint, tmp_path):
    url, state = endpoint
    cfg = config(url)
    approved = prepare_preview(cfg, scope(TEXT))
    limits = BatchLimits(1, 2)
    calls = []

    def make(root, service=cfg):
        return suggestion_request(
            service,
            approved,
            SuggestionCache(120, tmp_path),
            task="fields",
            inputs=[("scan-1", "text/1")],
            sources=[(root, "file.txt")],
            template_version="fields/1",
            protocol_version="json/1",
            current=lambda: True,
            credential_resolver=lambda name: calls.append(name) or SECRET,
        )

    def interrupt(done, total):
        raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError, match="interrupted"):
        run_batch([make("r1"), make("r2")], limits, progress=interrupt)
    assert len(state["requests"]) == 1
    with pytest.raises(NotAuthorized):
        make("r1", config(url, model="changed"))
    result = run_batch([make("r1"), make("r2"), make("r2")], limits)
    assert [r.status for r in result] == ["hit", "success", "shared"]
    assert len(state["requests"]) == len(calls) == 2


def test_persistent_cache_uses_scanned_context_not_request_body(tmp_path, monkeypatch):
    cfg = config(URL)
    data = scope(TEXT)
    preview = prepare_preview(cfg, data)
    value = parse_response(_good()[1], preview.scope)
    key = _key(preview)
    monkeypatch.setenv(cfg.credential_env, SECRET)
    disabled = SuggestionCache(0, tmp_path)
    disabled.save(key, value)
    disabled.clear()
    assert disabled.load(key, preview) is None and not list(tmp_path.iterdir())
    cache = SuggestionCache(120, tmp_path)
    cache.save(key, value)
    stored = cache.path.read_text("utf-8")
    assert all(raw not in stored for raw in [SECRET, TEXT, cfg.credential_env])
    reopened = SuggestionCache(120, tmp_path)
    assert reopened.load(key, preview) == value
    changed = replace(data.items[0], fields={"title": "其他项目"})
    for alternative in (
        _key(prepare_preview(cfg, replace(data, items=(changed,)))),
        _key(prepare_preview(config(URL, model="other"), data)),
        _key(prepare_preview(config(URL + "/other"), data)),
        _key(preview, inputs=[("scan-2", "text/1")]),
        _key(preview, inputs=[("scan-1", "text/2")]),
        _key(preview, task="relations"),
        _key(preview, template_version="fields/2"),
        _key(preview, protocol_version="json/2"),
    ):
        assert reopened.load(alternative, preview) is None
    monkeypatch.setattr("file_toolbox.core.document_ai.batch_cache.time", lambda: 1e12)
    assert reopened.load(key, preview) is None
    reopened.clear()
    assert not cache.path.exists()


def test_changing_ttl_does_not_revive_expired_or_evict_unrelated_entries(tmp_path, monkeypatch):
    preview = prepare_preview(config(URL), scope(TEXT))
    value = parse_response(_good()[1], preview.scope)
    short = SuggestionCache(10, tmp_path)
    long = SuggestionCache(120, tmp_path)
    now = 1_000.0
    monkeypatch.setattr("file_toolbox.core.document_ai.batch_cache.time", lambda: now)
    short.save("short", value)
    long.save("long", value)
    now += 11
    assert long.load("short", preview) is None
    assert short.load("long", preview) is None
    short.save("other", value)
    assert long.load("long", preview) == value


def test_corrupt_cache_is_not_a_decision_and_invalid_evidence_is_rejected(tmp_path):
    preview = prepare_preview(config(URL), scope(TEXT))
    key = _key(preview)
    value = parse_response(_good()[1], preview.scope)
    decision = tmp_path / "decisions.json"
    decision.write_bytes(b"manual")
    cache = SuggestionCache(300, tmp_path)
    cache.path.write_bytes(b"{")
    request = BatchRequest(
        ("one",),
        lambda cancel: value,
        load=lambda: cache.load(key, preview),
        save=lambda item: cache.save(key, item),
    )
    (result,) = run_batch([request], BatchLimits(1, 1))
    assert result.status == "success" and result.cache_warning
    assert cache.load(key, preview) == value
    cache.path.write_text(cache.path.read_text("utf-8").replace("ev-1", "ev-9"), encoding="utf-8")
    with pytest.raises(InvalidResponse):
        cache.load(key.replace("ev-1", "ev-9"), preview)
    cache.clear()
    assert decision.read_bytes() == b"manual"


def test_concurrent_writers_and_failed_replace_preserve_previous_success(tmp_path, monkeypatch):
    preview = prepare_preview(config(URL), scope(TEXT))
    value = parse_response(_good()[1], preview.scope)
    cache = SuggestionCache(120, tmp_path / "data")
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda k: cache.save(str(k), value), range(6)))

    def fail(*args):
        raise OSError("locked")

    monkeypatch.setattr("file_toolbox.core.document_ai.batch_cache.os.replace", fail)
    with pytest.raises(OSError):
        cache.save("failed", value)
    assert cache.load("failed", preview) is None
    assert all(cache.load(str(k), preview) == value for k in range(6))
