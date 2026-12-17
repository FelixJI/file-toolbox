"""本地固定样本与回环模拟对比。仅测候选流程，不衡量真实模型精度。"""

import json
from pathlib import Path
from time import perf_counter

from PIL import Image, ImageDraw
from test_document_ai_local_services import _content, mineru, tei
from test_document_ai_local_services import endpoint as endpoint

from file_toolbox.core.document_batch import ReviewSession, RootMap
from file_toolbox.core.document_batch.derived_compare import derived_candidates
from file_toolbox.core.document_batch.mineru_batch import plan_mineru, run_mineru
from file_toolbox.core.document_batch.rules import load_rules
from file_toolbox.core.document_batch.semantic import plan_semantic, run_semantic, semantic_texts


def _samples(root):
    a = root / "项目甲" / "6号线" / "2026"
    b = root / "项目乙" / "1号线" / "2026"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    im = Image.new("RGB", (720, 980), "white")
    dr = ImageDraw.Draw(im)
    dr.text(
        (60, 75),
        "Contract 74 - pump acceptance\nConfirm pressure above 20 bar for 3 minutes.",
        fill="black",
    )
    im.save(a / "影印原件.pdf", "PDF", resolution=96)
    (a / "设备验收.txt").write_text(
        "Contract 74 - pump acceptance\nConfirm pressure above 20 bar for 3 minutes.",
        encoding="utf8",
    )
    table = Image.new("RGB", (720, 980), "white")
    dr = ImageDraw.Draw(table)
    dr.text((60, 45), "Warehouse B2", fill="black")
    for y in [80, 130, 180, 230, 280]:
        dr.line((60, y, 660, y), fill="black")
    for x in [60, 260, 460, 660]:
        dr.line((x, 130 if x == 260 else 80, x, 280), fill="black")
    for y, row in enumerate(
        [
            ["Inventory 87", "", "Status"],
            ["Line", "Valve", "Approved"],
            ["C", "A9", "yes"],
            ["D", "H7", "no"],
        ]
    ):
        for x, item in enumerate(row):
            dr.text((70 + 200 * x, 95 + y * 50), item, fill="black")
    table.save(a / "附表.pdf", "PDF", resolution=96)
    (a / "库存单.txt").write_text(
        "Warehouse B2 Inventory 87\nLine Valve Approved\nC A9 yes\nD H7 no", encoding="utf8"
    )
    (a / "行车条件.txt").write_text(
        "列车进站前须核对本站停车许可，未接到允许信号时禁止驶入。", encoding="utf8"
    )
    (a / "安全提示.txt").write_text(
        "车辆到达站台之前应先获准停靠。若尚无放行指示，司机需在外等待。", encoding="utf8"
    )
    for folder in (a, b):
        (folder / "检查清单.txt").write_text(
            "每日例行检查：提交值班记录并核对人员签到表。\n所属" + folder.parents[1].name,
            encoding="utf8",
        )
    (b / "保密附件.txt").write_text("EXCLUDED_TOKEN", encoding="utf8")
    return a


def _embed(_handler, body):
    groups = (("列车", "车辆"), ("例行检查",), ("Warehouse",), ("Contract",))
    rows = [
        [float(any(term in text for term in group)) for group in groups]
        for text in json.loads(body)["inputs"]
    ]
    return 200, json.dumps(rows).encode()


def test_candidates_against_local_baseline(tmp_path, endpoint):
    folder = _samples(tmp_path)
    url, state = endpoint
    contract = (folder / "影印原件.pdf").read_bytes()
    table = (folder / "附表.pdf").read_bytes()

    def parse(_handler, body):
        if table in body:
            return 200, _content(
                {"type": "text", "page_idx": 0, "text": "Warehouse B2"},
                {
                    "type": "table",
                    "page_idx": 0,
                    "table_body": (
                        '<table><tr><th colspan="2">Inventory 87</th><th>Status</th></tr>'
                        "<tr><td>Line</td><td>Valve</td><td>Approved</td></tr>"
                        "<tr><td>C</td><td>A9</td><td>yes</td></tr>"
                        "<tr><td>D</td><td>H7</td><td>no</td></tr></table>"
                    ),
                },
            )
        if contract in body:
            return 200, _content(
                {
                    "type": "text",
                    "page_idx": 0,
                    "text": (folder / "设备验收.txt").read_text(encoding="utf8"),
                }
            )
        return 400, b"{}"

    state.update(mineru=parse, embed=_embed)
    roots = RootMap({"demo-a": tmp_path})
    rules = Path(__file__).resolve().parents[1] / "docs/document_batch_rules.example.json"
    start = perf_counter()
    baseline = ReviewSession().build(roots, rules=load_rules(rules))
    scanned = perf_counter()
    assert not state["requests"]
    assert [pair.kind for pair in baseline.comparisons] == ["same_name_conflict"]
    selected = [
        doc.scan.source
        for doc in baseline.documents
        if not doc.scan.source.relative_path.endswith("保密附件.txt")
    ]
    result = run_mineru(plan_mineru(mineru(url), roots, baseline, selected))
    derived = derived_candidates(roots, baseline, result, selected)
    parsed = perf_counter()
    texts = semantic_texts(roots, baseline, selected)
    semantic = run_semantic(plan_semantic(tei(url), baseline, texts, roots=roots))
    finished = perf_counter()
    assert {
        (Path(c.before.relative_path).name, Path(c.after.relative_path).name)
        for c in derived.candidates
    } == {("影印原件.pdf", "设备验收.txt"), ("附表.pdf", "库存单.txt")}
    assert all(c.evidence for c in derived.candidates)
    (fresh,) = semantic.fresh
    assert {Path(s.relative_path).name for s in (fresh.before, fresh.after)} == {
        "行车条件.txt",
        "安全提示.txt",
    }
    (conflict,) = (c for c in semantic.candidates if c.existing)
    assert conflict.project_conflict
    assert [path for _, path, _, _ in state["requests"]] == ["/file_parse", "/file_parse", "/embed"]
    assert all(b"EXCLUDED_TOKEN" not in body for *_, body in state["requests"])
    print(
        f"本地 {1000 * (scanned - start):.1f} ms / 0 请求，MinerU {1000 * (parsed - scanned):.1f} ms / 2 请求，TEI {1000 * (finished - parsed):.1f} ms / 1 请求，新增有效 3 对，新增误判 0 对，已有跨项目冲突 1 对"
    )
