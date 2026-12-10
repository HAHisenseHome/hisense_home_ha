"""遥控器仪表盘落地结果的持久化存储.

背景：ConfigEntry 里只有"用户当初选了哪种方式"（dashboard_id / view_path），
没有"实际建到了哪个 url_path"；而 remote 实体的 dashboard_created 标记只写在
hass.data 里，HA 一重启就丢，于是每个条目每次启动都会重跑建盘/写卡流程，带来
三个问题：
  1. 用户手动删除的仪表盘会被重新建出来；
  2. 电视端 HomeLink 重装导致 deviceId 变化时，会按新后缀再建一个盘，
     侧边栏入口越攒越多（历史遗留的 4637 / 4583 / c4a0 就是这么来的）；
  3. 每次重启都重写一遍视图结构（section 替换、主题写回）。

这里把"这个配置项最终落在哪个 url_path / 视图"落到 .storage 里：重启后先读
记录，只要**有记录就不再写任何卡片**——不管盘还在不在、卡片还在不在。于是
  1. 用户删掉卡片后不会再被写回（这是"删了又复活"的直接修法）；
  2. 用户删掉仪表盘后不会被重建；
  3. 电视端 HomeLink 重装导致 deviceId 变化时，也不会每重启一次就多一个盘。
想恢复卡片就删掉条目重新添加（async_remove_entry 会一并清掉这条记录）。

存储结构（单文件，按 entry_id 分桶）：
    {"entries": {"<entry_id>": {"url_path": str, "view_path": str,
                                "entity_id": str, "state": str,
                                "updated_at": str}}}
state 取值见 const.py 的 RECORD_STATE_CREATED / RECORD_STATE_DISMISSED：
两种状态的重启行为一致（都跳过），只记录当初为什么停手。
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = f"{DOMAIN}.dashboard"
STORAGE_VERSION = 1


class DashboardStateStore:
    """按配置项记录遥控器仪表盘的落地结果."""

    def __init__(self, hass: HomeAssistant) -> None:
        """初始化存储对象（首次读写时才真正加载文件）."""
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._data: dict[str, Any] | None = None

    async def _async_load(self) -> dict[str, Any]:
        """加载并缓存整个存储文件."""
        if self._data is None:
            raw = await self._store.async_load()
            data = raw if isinstance(raw, dict) else {}
            data.setdefault("entries", {})
            self._data = data
        return self._data

    async def async_get(self, entry_id: str) -> dict[str, Any] | None:
        """取某个配置项的记录；没有记录返回 None."""
        data = await self._async_load()
        entries = data.get("entries") or {}
        record = entries.get(entry_id)
        return record if isinstance(record, dict) else None

    async def async_set(self, entry_id: str, value: dict[str, Any]) -> None:
        """写入/覆盖某个配置项的记录."""
        data = await self._async_load()
        data.setdefault("entries", {})[entry_id] = {
            **value,
            "updated_at": dt_util.utcnow().isoformat(),
        }
        await self._store.async_save(data)
        _LOGGER.debug("[Dashboard] 记录 %s 的落地结果: %s", entry_id, value)

    async def async_remove(self, entry_id: str) -> None:
        """删除配置项时清理记录，避免残留成垃圾."""
        data = await self._async_load()
        entries = data.get("entries") or {}
        if entries.pop(entry_id, None) is None:
            return
        await self._store.async_save(data)


def async_get_state_store(hass: HomeAssistant) -> DashboardStateStore:
    """取当前 HA 实例的存储对象.

    同一 HA 实例只保留一个 Store 对象：多个实例各自持锁，并发写会互相覆盖。
    """
    domain_data = hass.data.setdefault(DOMAIN, {})
    store = domain_data.get("dashboard_state")
    if not isinstance(store, DashboardStateStore):
        store = DashboardStateStore(hass)
        domain_data["dashboard_state"] = store
    return store
