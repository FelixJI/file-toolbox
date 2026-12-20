"""重命名模板的文件事务。读取独立快照，修改时在锁内重新读取最新记录。"""

import json
from datetime import datetime
from pathlib import Path
from typing import NotRequired, TypedDict, TypeGuard

from file_toolbox.common.atomic_json import write_json_atomic
from file_toolbox.common.paths import get_data_dir
from file_toolbox.common.store_lock import DEFAULT_TIMEOUT_SECONDS, file_transaction_lock


class TemplateData(TypedDict):
    operations: list[dict[str, object]]
    description: NotRequired[str]
    created_at: NotRequired[str]
    updated_at: NotRequired[str]


class NamedTemplate(TemplateData):
    name: str


def _valid_template(data: object) -> TypeGuard[TemplateData]:
    """持久层只校验结构，操作类型与参数语义由重命名服务判断。"""
    if not isinstance(data, dict):
        return False
    rules = data.get("operations")
    return (
        isinstance(rules, list)
        and bool(rules)
        and all(
            isinstance(op, dict)
            and isinstance(op.get("type"), str)
            and isinstance(op.get("params", {}), dict)
            for op in rules
        )
        and all(
            isinstance(data.get(k, ""), str) for k in ("created_at", "updated_at", "description")
        )
    )


class RenameTemplateService:
    def __init__(
        self,
        config_path: str | Path | None = None,
        *,
        lock_timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._lock_timeout = lock_timeout
        self.config_path = (
            Path(config_path)
            if config_path is not None
            else get_data_dir() / "rename_templates.json"
        )

    @property
    def templates(self) -> dict[str, TemplateData]:
        """按需读取。只有文件不存在代表尚未保存过模板。"""
        try:
            data: object = json.loads(self.config_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise OSError(f"无法读取模板文件 {self.config_path}（{exc}）") from exc
        if not isinstance(data, dict) or not all(
            name.strip() and _valid_template(entry) for name, entry in data.items()
        ):
            raise OSError(f"模板格式有误，请检查文件 {self.config_path}")
        return data

    def _save(self, templates: dict[str, TemplateData]) -> None:
        try:
            write_json_atomic(self.config_path, templates, indent=2)
        except (OSError, TypeError, ValueError) as exc:
            raise OSError(f"保存模板失败，原文件未更改（{exc}）") from exc

    def _put(
        self,
        name: str,
        operations: list[dict[str, object]],
        description: str,
        *,
        update: bool,
        expected: TemplateData | None = None,
    ) -> bool:
        entry = TemplateData(operations=operations, description=description)
        if not name.strip() or not _valid_template(entry):
            return False
        with file_transaction_lock(self.config_path, timeout=self._lock_timeout):
            templates = self.templates
            if (name in templates) != update:
                return False
            # 覆盖确认框打开时其他窗口仍可保存，比较用户当时看到的那份记录。
            if expected is not None and templates.get(name) != expected:
                return False
            now = datetime.now().isoformat()
            if update:
                templates[name].update(entry)
            else:
                templates[name] = entry
                entry["created_at"] = now
            templates[name]["updated_at"] = now
            self._save(templates)
        return True

    def add_template(
        self, name: str, operations: list[dict[str, object]], description: str = ""
    ) -> bool:
        return self._put(name, operations, description, update=False)

    def update_template(
        self,
        name: str,
        operations: list[dict[str, object]],
        description: str = "",
        *,
        expected: TemplateData | None = None,
    ) -> bool:
        return self._put(name, operations, description, update=True, expected=expected)

    def delete_template(self, name: str) -> bool:
        with file_transaction_lock(self.config_path, timeout=self._lock_timeout):
            templates = self.templates
            if name not in templates:
                return False
            del templates[name]
            self._save(templates)
        return True

    def get_template(self, name: str) -> TemplateData | None:
        return self.templates.get(name)

    def get_all_templates(self) -> list[NamedTemplate]:
        result = [
            NamedTemplate(
                name=name,
                operations=data["operations"],
                description=data.get("description", ""),
                created_at=data.get("created_at", ""),
                updated_at=data.get("updated_at", ""),
            )
            for name, data in self.templates.items()
        ]
        result.sort(key=lambda t: t.get("updated_at", ""), reverse=True)
        return result

    def template_exists(self, name: str) -> bool:
        return name in self.templates

    def rename_template(self, old_name: str, new_name: str) -> bool:
        with file_transaction_lock(self.config_path, timeout=self._lock_timeout):
            templates = self.templates
            if not new_name.strip() or old_name not in templates or new_name in templates:
                return False
            templates[new_name] = templates.pop(old_name)
            templates[new_name]["updated_at"] = datetime.now().isoformat()
            self._save(templates)
        return True

    def clear_all(self) -> None:
        with file_transaction_lock(self.config_path, timeout=self._lock_timeout):
            if self.templates:
                self._save({})

    def export_template(self, name: str, file_path: str) -> bool:
        try:
            template = self.get_template(name)
            target = Path(file_path)
            if not template or target.resolve() == self.config_path.resolve():
                return False
            write_json_atomic(target, {"template_name": name, "template_data": template}, indent=2)
            return True
        except OSError:
            return False

    def import_template(self, file_path: str) -> str | None:
        try:
            data: object = json.loads(Path(file_path).read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            original = data.get("template_name")
            entry = data.get("template_data")
            if not isinstance(original, str) or not original.strip() or not _valid_template(entry):
                return None
            with file_transaction_lock(self.config_path, timeout=self._lock_timeout):
                templates = self.templates
                name = original
                counter = 1
                while name in templates:
                    name = f"{original}_{counter}"
                    counter += 1
                entry["updated_at"] = datetime.now().isoformat()
                templates[name] = entry
                self._save(templates)
            return name
        except (OSError, ValueError):
            return None
