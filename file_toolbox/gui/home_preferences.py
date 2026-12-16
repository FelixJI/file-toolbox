"""首页偏好：通过现有 settings 入口保存稳定 ID，不保存页面或文件路径。"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, replace

from file_toolbox.common import settings

PREFERENCE_KEY = "workspace/home"
RECENT_LIMIT = 8


def _valid_ids(value: object, known_ids: Collection[str]) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(
        dict.fromkeys(item for item in value if isinstance(item, str) and item in known_ids)
    )


@dataclass(frozen=True)
class HomePreferences:
    favorites: tuple[str, ...] = ()
    recent: tuple[str, ...] = ()
    last_tool: str | None = None
    restore_last: bool = True

    @classmethod
    def load(cls, known_ids: Collection[str]) -> HomePreferences:
        raw: object = settings.get(PREFERENCE_KEY)
        if not isinstance(raw, dict):
            return cls()
        last: object = raw.get("last_tool")
        # 老配置缺少开关时沿用默认；显式坏值不能授权首屏构造工具。
        restore: object = raw.get("restore_last", True)
        return cls(
            favorites=_valid_ids(raw.get("favorites"), known_ids),
            recent=_valid_ids(raw.get("recent"), known_ids)[:RECENT_LIMIT],
            last_tool=last if isinstance(last, str) and last in known_ids else None,
            restore_last=restore is True,
        )

    def save(self) -> None:
        settings.set(
            PREFERENCE_KEY,
            {
                "favorites": list(self.favorites),
                "recent": list(self.recent),
                "last_tool": self.last_tool,
                "restore_last": self.restore_last,
            },
        )

    def visited(self, tool_id: str) -> HomePreferences:
        recent = (tool_id, *(item for item in self.recent if item != tool_id))
        return replace(self, last_tool=tool_id, recent=recent[:RECENT_LIMIT])

    def toggle_favorite(self, tool_id: str) -> HomePreferences:
        if tool_id in self.favorites:
            favorites = tuple(item for item in self.favorites if item != tool_id)
        else:
            favorites = (*self.favorites, tool_id)
        return replace(self, favorites=favorites)
