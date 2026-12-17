"""批次只处理选中范围内的有向对；建议与人工决定分离。"""

from dataclasses import replace

import pytest
from test_document_batch_relations import A, B, config, reply, write_pair
from test_document_batch_relations import endpoint as endpoint

from file_toolbox.core.document_ai import BatchLimits, NotEnabled, SuggestionCache
from file_toolbox.core.document_batch import ReviewSession, RootMap
from file_toolbox.core.document_batch.relations_batch import plan_relation_batch, run_relation_batch


def test_batch_bound_to_selected_pair_and_local_context(endpoint, tmp_path):
    url, state = endpoint
    write_pair(tmp_path)
    roots = RootMap({"r": tmp_path})
    report = ReviewSession().build(roots)
    pair = next(p for p in report.comparisons if {p.before, p.after} == {A, B})
    key = pair.before, pair.after
    repeated = replace(report, comparisons=(*report.comparisons, pair))
    limits = BatchLimits(1, 1)
    cache = SuggestionCache(120, tmp_path / "cache")
    cfg = config(url)

    def plan(**kwargs):
        return plan_relation_batch(
            roots, repeated, [B, A, A], cfg, limits=limits, cache_seconds=120, **kwargs
        )

    with pytest.raises(NotEnabled):
        plan_relation_batch(roots, report, [A, B], replace(cfg, enabled=False), limits=limits)
    with pytest.raises(ValueError, match="候选对"):
        plan_relation_batch(roots, report, [A], cfg, limits=limits)
    batch = plan()
    assert len(batch.items) == batch.send_count() == 1 and batch.items[0].source == key
    assert "独立.txt" not in str(batch.describe()) and "3/3" in batch.describe(bodies=False)[-1]
    with pytest.raises(ValueError, match="时效"):
        run_relation_batch(batch, SuggestionCache(0, tmp_path))
    assert run_relation_batch(batch, cache, skip={0}).counts()["skipped"] == 1
    assert not state["requests"] and not cache.path.exists()

    state["chat"] = reply(to_verify=["先核实原件"])
    result = run_relation_batch(batch, cache)
    assert result.counts()["success"] == 1 and not result.failed()
    assert not result.outcomes[0].suggestions.adoptable
    cached = run_relation_batch(plan(), cache).outcomes[0]
    assert cached.status == "hit" and not cached.suggestions.adoptable
    assert len(state["requests"]) == 1
    state["chat"] = reply()
    changed = plan(extra_facts={key: ("A 与 B 当前在同一人工组",)})
    assert changed.items[0].key != batch.items[0].key
    assert run_relation_batch(changed, cache).outcomes[0].suggestions.adoptable
    assert len(state["requests"]) == 2

    roots.path_for(A).write_text("另一个版本", encoding="utf-8")
    stale = run_relation_batch(batch, cache)
    assert stale.failed() == {key} and stale.outcomes[0].suggestions is None
    assert len(state["requests"]) == 2


def test_changed_during_request_discarded_before_cache(endpoint, tmp_path):
    url, state = endpoint
    write_pair(tmp_path)
    roots = RootMap({"r": tmp_path})
    report = ReviewSession().build(roots)
    batch = plan_relation_batch(
        roots, report, [A, B], config(url), limits=BatchLimits(1, 2, 1), cache_seconds=60
    )
    cache = SuggestionCache(60, tmp_path / "cache")

    def modify():
        roots.path_for(B).write_text("并发更改", encoding="utf-8")
        return reply()

    state["chat"] = modify
    result = run_relation_batch(batch, cache)
    assert result.counts()["failed"] == 1 and result.outcomes[0].error == "stale"
    assert result.outcomes[0].suggestions is None and not cache.path.exists()
    assert len(state["requests"]) == 1
