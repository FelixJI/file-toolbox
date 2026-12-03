"""考勤方案存储测试。"""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from file_toolbox.core.attendance import (
    AttendancePlan,
    AttendancePlanStore,
    CellRef,
    EmployeeGroupOverride,
    GroupSheetConfig,
    SourceLayout,
    TargetLayout,
)


def _plan(name: str = "市场部") -> AttendancePlan:
    return AttendancePlan(
        name=name,
        template_path=Path("template.xlsx"),
        source=SourceLayout(
            "Sheet1", CellRef.parse("A2"), CellRef.parse("C2"), CellRef.parse("G2")
        ),
        target=TargetLayout(
            "出勤明细", CellRef.parse("C7"), CellRef.parse("D7"), "考勤汇总表", CellRef.parse("C8")
        ),
    )


def test_concurrent_store_saves_preserve_both_plans(tmp_path, monkeypatch, store_lock_probe):
    store = AttendancePlanStore(tmp_path / "plans.json")
    second = AttendancePlanStore(store.config_path)
    writing, resume = Event(), Event()
    _, contender_progressed = store_lock_probe
    original_write = store._write

    def paused_write(payload):
        writing.set()
        assert resume.wait(10)
        original_write(payload)

    monkeypatch.setattr(store, "_write", paused_write)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(store.save, _plan("B"))
        try:
            assert writing.wait(10)
            other = pool.submit(second.save, _plan("A"))
            other.add_done_callback(lambda _: contender_progressed.set())
            assert contender_progressed.wait(10)
        finally:
            resume.set()
        first.result(timeout=10)
        other.result(timeout=10)

    assert [plan.name for plan in store.list()] == ["A", "B"]
    assert store.get("A") == _plan("A")
    assert store.delete("A") is True
    assert store.get("A") is None
    assert store.delete("missing") is False


def test_store_requires_explicit_overwrite(tmp_path):
    store = AttendancePlanStore(tmp_path / "plans.json")
    store.save(_plan())
    with pytest.raises(ValueError, match="已存在"):
        store.save(_plan())
    store.save(_plan(), overwrite=True)


def test_store_persists_group_output_adjustments(tmp_path):
    store = AttendancePlanStore(tmp_path / "plans.json")
    plan = replace(
        _plan(),
        split_by_group=True,
        employee_group_overrides=(EmployeeGroupOverride("张三", "销售组", "管理组"),),
        group_sheet_configs=(GroupSheetConfig("管理组", "管理明细", "管理汇总"),),
    )

    store.save(plan)

    assert store.get(plan.name) == plan
    payload = json.loads(store.config_path.read_text(encoding="utf-8"))
    saved_plan = payload["plans"][plan.name]
    assert saved_plan["schema_version"] == 5
    assert saved_plan["employee_group_overrides"] == [
        {"employee_name": "张三", "source_group": "销售组", "target_group": "管理组"}
    ]
    assert saved_plan["group_sheet_configs"] == [
        {
            "attendance_group": "管理组",
            "detail_sheet": "管理明细",
            "summary_sheet": "管理汇总",
            "group_alias": "",
        }
    ]


def test_store_corrupt_or_invalid_file_falls_back_empty(tmp_path):
    path = tmp_path / "plans.json"
    store = AttendancePlanStore(path)
    for content in (b"not json", b"\xff", b'{"schema_version":99,"plans":{}}'):
        path.write_bytes(content)
        assert store.list() == []
        with pytest.raises(OSError, match="plans.json"):
            store.save(_plan())
        assert path.read_bytes() == content


def test_store_skips_invalid_plan_but_keeps_valid(tmp_path):
    store = AttendancePlanStore(tmp_path / "plans.json")
    store.save(_plan())
    payload = json.loads(store.config_path.read_text(encoding="utf-8"))
    unreadable = {"schema_version": 99, "future_option": [1, 2]}
    payload["plans"]["bad"] = unreadable
    store.config_path.write_text(json.dumps(payload), encoding="utf-8")
    assert [plan.name for plan in store.list()] == ["市场部"]
    store.save(_plan("新方案"))
    assert store.delete("市场部")
    assert json.loads(store.config_path.read_text(encoding="utf-8"))["plans"]["bad"] == unreadable
    assert store.list() == [_plan("新方案")]
    with pytest.raises(OSError, match="bad"):
        store.save(_plan("bad"), overwrite=True)


def test_store_write_failure_cleans_temp(tmp_path, monkeypatch):
    path = tmp_path / "plans.json"
    store = AttendancePlanStore(path)
    unrelated = tmp_path / ".plans.json.tmp"
    unrelated.write_bytes(b"existing")

    def fail_replace(source, target):
        raise OSError("locked")

    monkeypatch.setattr("file_toolbox.core.attendance.plan_store.os.replace", fail_replace)
    with pytest.raises(OSError, match="保存考勤方案失败"):
        store.save(_plan())
    assert unrelated.read_bytes() == b"existing"
    assert list(tmp_path.glob("*.tmp")) == [unrelated]
