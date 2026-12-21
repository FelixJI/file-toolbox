"""合并为单个编辑窗口后，只有明确选择删除才能保存空替换。"""

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog

from file_toolbox.gui.controllers.operation_params import OperationParamCollector
from file_toolbox.gui.dialogs.qt_prompter import QInputDialogPrompter
from file_toolbox.gui.dialogs.replacement_editor import ReplacementEditor


def test_delete_requires_an_explicit_choice_and_keeps_draft_when_unchecked(app):
    editor = ReplacementEditor(None, regex=False, find="", replacement=None, case_sensitive=False)
    editor.show()
    assert not editor.save.isEnabled()
    editor.find_input.setText("旧地址")
    assert not editor.save.isEnabled()
    editor.replacement.setText("新地址")
    assert editor.save.isEnabled()
    editor.delete_matches.click()
    assert editor.save.isEnabled() and not editor.replacement.isEnabled()
    assert editor.values() == ("旧地址", "", False)
    editor.delete_matches.click()
    assert editor.values() == ("旧地址", "新地址", False)
    editor.find_input.setText("   ")
    assert not editor.save.isEnabled()
    editor.close()


def test_invalid_regex_can_be_corrected_without_losing_inputs(app):
    editor = ReplacementEditor(None, regex=True, find="(", replacement=r"\1", case_sensitive=True)
    editor.show()
    editor.save.click()
    assert editor.isVisible() and "正则" in editor.hint.text()
    assert editor.replacement.text() == r"\1"
    editor.find_input.setText("(甲)")
    editor.sensitive.click()
    editor.save.click()
    assert editor.result() == QDialog.DialogCode.Accepted
    assert editor.values() == ("(甲)", r"\1", False)


@pytest.mark.parametrize("accept", [True, False])
def test_edit_existing_deletion_in_one_real_modal(app, accept):
    collector = OperationParamCollector(QInputDialogPrompter())
    existing = {"find": "Abc", "replace": "", "case_sensitive": True}
    before = []

    def interact():
        dialog = app.activeModalWidget()
        if not isinstance(dialog, ReplacementEditor):
            if dialog:
                dialog.close()
            return
        before.append((dialog.values(), dialog.delete_matches.isChecked()))
        dialog.delete_matches.click()
        dialog.replacement.setText("甲")
        dialog.sensitive.click()
        if accept:
            dialog.save.click()
        else:
            QTest.keyClick(dialog, Qt.Key.Key_Escape)

    QTimer.singleShot(0, interact)
    result = collector.collect("simple_replace", existing)
    assert before == [(("Abc", "", True), True)]
    assert result == ({"find": "Abc", "replace": "甲", "case_sensitive": False} if accept else None)
    assert existing == {"find": "Abc", "replace": "", "case_sensitive": True}
