"""Word 正文、页眉及文本框只处理一次，预览与写入覆盖相同区域。"""

import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest

from file_toolbox.core.batch_replace.handlers.word_handler import WordHandler

_RULE = {
    "type": "simple_replace",
    "params": {"find": "M0", "replace": "M0x", "case_sensitive": True},
}


def _range(text, story_type):
    area = MagicMock()
    area.Text = text
    area.StoryType = story_type
    area.Find.Execute.return_value = "M0" in text
    return area


def _document():
    body = _range("M0", 1)
    note = _range("M0", 2)
    frame = _range("M0 M0", 5)
    header = _range("M0", 7)
    box = SimpleNamespace(
        ID=41,
        Type=17,
        TextFrame=SimpleNamespace(
            HasText=True, Previous=None, ContainingRange=frame, TextRange=frame
        ),
    )
    group = SimpleNamespace(ID=77, Type=6, GroupItems=[box])
    shared = SimpleNamespace(Exists=True, Range=header, Shapes=[group])
    other = SimpleNamespace(Exists=True, Range=_range("\r", 9), Shapes=[group])
    # Word 可以从页眉和页脚两处返回同一个形状。后续节还可能继承上一节。
    inherited = SimpleNamespace(Exists=True, LinkToPrevious=True, Range=header, Shapes=[group])
    sections = [
        SimpleNamespace(Headers=[shared], Footers=[other]),
        SimpleNamespace(Headers=[inherited], Footers=[SimpleNamespace(Exists=False)]),
    ]
    doc = SimpleNamespace(
        Content=body, StoryRanges=[body, note, header], Shapes=[], Sections=sections
    )
    return doc, (body, note, header, frame)


def test_preview_and_execution_visit_each_word_range_once_including_grouped_boxes():
    doc, areas = _document()
    handler = WordHandler()
    assert handler._extract_all_text(doc).count("M0") == 5
    assert handler._execute_operation(doc, _RULE) == 5
    for area in areas:
        action = area.Find.Execute
        action.assert_called_once()
        args = action.call_args.kwargs
        assert (args["FindText"], args["ReplaceWith"], args["Replace"]) == ("M0", "M0x", 2)
        assert args["Wrap"] == 0 and args["MatchCase"] and not args["MatchWildcards"]


def test_word_frame_failure_reaches_the_batch_instead_of_saving_a_partial_document():
    doc, areas = _document()
    areas[-1].Find.Execute.side_effect = RuntimeError("文本框被锁定")
    with pytest.raises(RuntimeError, match="文本框被锁定"):
        WordHandler()._execute_operation(doc, _RULE)


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("FILE_TOOLBOX_REAL_WORD") != "1",
    reason="需要显式启用本机 Microsoft Word 真机验证",
)
@pytest.mark.parametrize(
    ("wildcards", "upgrade"),
    [(False, False), (True, False), (False, True)],
    ids=["plain", "wildcards", "upgrade-doc"],
)
def test_real_word_replaces_body_and_header_boxes_once(tmp_path, wildcards, upgrade):
    from file_toolbox.common.office_session import (
        ComSession,
        dispose_office_app,
        init_isolated_office_app,
    )

    path = tmp_path / ("正文和页眉.doc" if upgrade else "正文和页眉.docx")
    with ComSession():
        app = init_isolated_office_app("Word.Application")
        try:
            doc = app.Documents.Add()
            try:
                doc.Content.Text = "M0"
                doc.Shapes.AddTextbox(1, 65, 55, 220, 45).TextFrame.TextRange.Text = "M0"
                header = doc.Sections(1).Headers(1)
                header.Range.Text = "M0"
                header.Shapes.AddTextbox(1, 60, 5, 220, 40).TextFrame.TextRange.Text = "M0"
                del header
                doc.SaveAs2(str(path), FileFormat=0 if upgrade else 12)
            finally:
                doc.Close(False)
                del doc
        finally:
            dispose_office_app(app, "Word.Application", raise_on_error=True)
            del app

    rule = (
        {"type": "regex_replace", "params": {"pattern": "M[0-9]", "replace": "M0x"}}
        if wildcards
        else _RULE
    )
    handler = WordHandler()
    assert handler.read_content(path).count("M0") == 4
    result = handler.batch_replace([path], [rule], upgrade_format=upgrade)
    assert not result["errors"] and result["success_count"] == 1, result
    if upgrade:
        assert not path.exists()
    with ZipFile(path.with_suffix(".docx")) as archive:
        for part in ("word/document.xml", "word/header"):
            fields = [
                node.text
                for name in archive.namelist()
                if name.startswith(part) and name.endswith(".xml")
                for node in ElementTree.fromstring(archive.read(name)).iter()
                if node.tag.endswith("}t") and node.text
            ]
            # OOXML 可能同时存储现代形状和旧版兼容标记。
            assert len(fields) >= 2 and set(fields) == {"M0x"}, fields
    assert result["total_replacements"] == 4


class _WordFindRange:
    """Word 的 Execute 会把副本的范围缩小到本次匹配。"""

    def __init__(self, spans):
        self.Start = 7
        self.End = 19
        self.spans = iter(spans)
        self.Find = SimpleNamespace(Execute=self._find)

    def _find(self, **options):
        assert options["MatchWildcards"] and options["Wrap"] == 0
        assert "Replace" not in options and "ReplaceWith" not in options
        span = next(self.spans, None)
        if span is None:
            return False
        start, end = span
        assert self.Start <= start <= end <= self.End
        self.Start, self.End = span
        return True


@pytest.mark.parametrize("end", [17, 19])
def test_word_wildcards_count_all_matches_and_replace_once(end):
    area = _range("M0  M1    M2", 1)
    area.Duplicate = _WordFindRange([(7, 9), (11, 13), (end - 2, end)])
    doc = SimpleNamespace(Content=area, StoryRanges=[], Shapes=[], Sections=[])
    rule = {"type": "regex_replace", "params": {"pattern": "M[0-9]", "replace": "x"}}
    assert WordHandler()._execute_operation(doc, rule) == 3
    area.Find.Execute.assert_called_once()
    assert area.Find.Execute.call_args.kwargs["Replace"] == 2


def test_word_wildcards_stop_before_replacement_when_native_search_stalls():
    area = _range("M0", 1)
    area.Duplicate = _WordFindRange([(7, 7)])
    doc = SimpleNamespace(Content=area, StoryRanges=[], Shapes=[], Sections=[])
    rule = {"type": "regex_replace", "params": {"pattern": "M[0-9]", "replace": ""}}
    with pytest.raises(RuntimeError, match="没有前进"):
        WordHandler()._execute_operation(doc, rule)
    area.Find.Execute.assert_not_called()
