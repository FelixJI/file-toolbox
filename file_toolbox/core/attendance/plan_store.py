"""考勤方案的严格、原子 JSON 存储。"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping
from pathlib import Path
from tempfile import NamedTemporaryFile

from file_toolbox.common.paths import get_data_dir
from file_toolbox.common.store_lock import file_transaction_lock
from file_toolbox.core.attendance.types import AttendancePlan, plan_from_dict, plan_to_dict


class AttendancePlanStore:
    """以方案名称为键保存 AttendancePlan。"""

    def __init__(self, config_path: Path | None = None) -> None:
        self.config_path = config_path or (get_data_dir() / "attendance_plans.json")

    def _read(self) -> tuple[dict[str, object], dict[str, object]]:
        """返回原始文档及其中的方案字典，编辑单个方案时保留其他记录。"""
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = {"schema_version": 1, "plans": {}}
        except (OSError, ValueError) as exc:
            raise OSError(f"无法读取考勤方案文件 {self.config_path}: {exc}") from exc
        if not isinstance(raw, dict) or raw.get("schema_version") != 1:
            raise OSError(f"考勤方案文件格式或版本不受支持: {self.config_path}")
        entries = raw.get("plans")
        if not isinstance(entries, dict):
            raise OSError(f"考勤方案文件缺少有效的 plans 字典: {self.config_path}")
        return raw, entries

    @staticmethod
    def _valid_plans(entries: Mapping[str, object]) -> Iterator[tuple[str, AttendancePlan]]:
        for key, value in entries.items():
            try:
                plan = plan_from_dict(value)
            except ValueError:
                continue
            yield key, plan

    def _load(self) -> dict[str, AttendancePlan]:
        try:
            _, entries = self._read()
        except OSError:
            return {}
        return {plan.name: plan for _, plan in self._valid_plans(entries)}

    def _stored_key(self, entries: Mapping[str, object], name: str) -> str | None:
        # 历史读取按方案自身的名称查找，键名可能与显示名称不同。
        keys = [key for key, plan in self._valid_plans(entries) if plan.name == name]
        if len(keys) > 1:
            raise OSError(f"考勤方案文件 {self.config_path} 中存在重名方案: {name}")
        return keys[0] if keys else None

    def _write(self, payload: Mapping[str, object]) -> None:
        temp_path: Path | None = None
        try:
            with NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.config_path.parent,
                prefix=f".{self.config_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temp_path = Path(stream.name)
                json.dump(payload, stream, ensure_ascii=False, indent=2)
            os.replace(temp_path, self.config_path)
            temp_path = None
        except OSError as exc:
            raise OSError(f"保存考勤方案失败: {exc}") from exc
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def list(self) -> list[AttendancePlan]:
        return sorted(self._load().values(), key=lambda plan: plan.name)

    def get(self, name: str) -> AttendancePlan | None:
        return self._load().get(name)

    def save(self, plan: AttendancePlan, *, overwrite: bool = False) -> None:
        with file_transaction_lock(self.config_path):
            payload, entries = self._read()
            key = self._stored_key(entries, plan.name)
            if key is not None and not overwrite:
                raise ValueError(f"方案已存在: {plan.name}")
            if key is None and plan.name in entries:
                raise OSError(f"原有方案记录占用了名称: {plan.name}")
            entries[plan.name if key is None else key] = plan_to_dict(plan)
            self._write(payload)

    def delete(self, name: str) -> bool:
        with file_transaction_lock(self.config_path):
            payload, entries = self._read()
            key = self._stored_key(entries, name)
            if key is None:
                return False
            del entries[key]
            self._write(payload)
            return True
