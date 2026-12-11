"""应用列表管理模块.

职责（只做应用列表这一件事，不持有 HA 实体）：
  - 向电视发布 getapps 请求，接收电视回推的 apps 列表并缓存；
  - 把 base64 PNG 图标落盘到 <config>/www/hisense_home/apps/，
    供 Lovelace 卡片用 /local/ URL 引用（图标不进实体属性，避免状态体积爆炸）；
  - 应用列表变化时通知订阅者（media_player 实体、仪表盘写入逻辑）；
  - 把"应用名 / 包名"统一解析成 launchapp 的 (type, id)。

数据流：
  TVRemote 建连成功 → AppListManager.async_request_apps()
    → publish /hisense_home_ha/tv/homelink_cmd/actions/getapps
    → TVMQTTClient 收到 /hisense_home_ha/smart_box/homelink/data/apps
    → AppListManager.async_handle_message() 解析 + 落盘图标 + 通知订阅者
    → TVMediaPlayer 刷新 source_list / 重写仪表盘应用宫格

回推语义（新指令集）：
  电视端回推 {"type": "0"|"1", "apps": [{"name", "package", "icon"}]}：
    type=0 —— 应用无更新，不携带 apps，HA 保留现有列表，只刷新心跳时间；
    type=1 —— 应用有更新，携带全量 apps，整体覆盖并通知订阅者。

刷新策略：
  建连 / 重连成功后拉一次，之后每 APP_LIST_POLL_INTERVAL 秒补发一条 getapps
  （仅在 MQTT 已连接时）。内容未变化时只更新 last_updated，
  不通知订阅者，因此不会重复写实体状态与仪表盘。

失败回退：
  每次拿到有效列表都会把结果写进 <config>/.storage/hisense_home.apps.<设备>，
  HA 启动时先加载这份缓存。因此电视关机、MQTT 未连通、或回推了空列表
  （视为"本次未获取成功"）时，实体 source_list 与仪表盘应用宫格仍然展示
  最后一次成功的数据，而不是退回"尚未上报应用列表"占位。
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    APP_CACHE_STORAGE_KEY,
    APP_CACHE_STORAGE_VERSION,
    APP_ICON_DIR,
    APP_ICON_URL_PREFIX,
    APP_LAUNCH_TYPE_AUTO,
    APP_LAUNCH_TYPE_PACKAGE,
    APP_LIST_ATTEMPTS,
    APP_LIST_TIMEOUT,
    APP_PUSH_TYPE_FULL,
    APP_PUSH_TYPE_UNCHANGED,
    MQTT_GETAPPS_PAYLOAD,
    MQTT_TOPIC_APPS,
    MQTT_TOPIC_GETAPPS,
    MQTT_TOPIC_LAUNCHAPP,
)

_LOGGER = logging.getLogger(__name__)

# 文件名里只保留这些字符，其余（含 . 与 : 之外的符号）统一替换为下划线
_UNSAFE_FILENAME_CHARS = re.compile(r"[^0-9A-Za-z._-]")

# 电视端可能带 data URL 前缀，也可能直接给裸 base64，两种都接受
_DATA_URL_PREFIXES = (
    "data:image/png;base64,",
    "data:image/jpeg;base64,",
    "data:image/jpg;base64,",
    "data:image/webp;base64,",
)

# 发布通道签名：topic + payload → 交给 TVMQTTClient.publish
Publisher = Callable[[str, str], Awaitable[None]]


def _icon_filename(package: str) -> str:
    """把包名转成安全的图标文件名."""
    return f"{_UNSAFE_FILENAME_CHARS.sub('_', package)}.png"


class AppListManager:
    """单台电视的应用列表缓存与请求调度器."""

    def __init__(self, hass: HomeAssistant, device_id: str) -> None:
        """初始化管理器.

        Args:
            hass: HA 实例，用于线程池写文件和读配置目录。
            device_id: 设备标识，仅用于日志定位（topic 本身不带 device_id）。
        """
        self._hass = hass
        self._device_id = device_id

        # 归一化后的应用列表，元素固定含 name / package，可能含 icon_url
        self._apps: list[dict] = []
        # 应用列表内容签名，用于跳过无变化的重复通知与重复写仪表盘
        self._signature: str | None = None
        # 最近一次收到有效应用列表的时间（供实体属性展示，便于确认轮询在跑）
        self._last_updated: datetime | None = None
        # 当前列表是否来自本地缓存（尚未拿到电视本次回推），仅用于日志与实体属性
        self._from_cache = False

        # 本地缓存：<config>/.storage/hisense_home.apps.<device_id>
        # 获取失败（电视关机 / MQTT 未连 / 回推空列表）时用它兜底
        self._cache_store: Store[dict] = Store(
            hass,
            APP_CACHE_STORAGE_VERSION,
            f"{APP_CACHE_STORAGE_KEY}.{_UNSAFE_FILENAME_CHARS.sub('_', device_id)}",
        )

        # 本管理器写过的图标文件名。卸载应用后的图标清理只动这些文件，
        # 避免多台电视共用 www/hisense_home/apps 时互相删掉对方的图标。
        self._written_icons: set[str] = set()

        # 由 TVRemote 在创建 MQTT 客户端后注入，管理器自身不建连接
        self._publisher: Publisher | None = None

        # 订阅者：应用列表变化时逐个回调（同步、无参）
        self._listeners: list[Callable[[], None]] = []

        # 图标落盘目录：<config>/www/hisense_home/apps
        self._icon_dir = Path(hass.config.path("www")) / APP_ICON_DIR

        # 一次 getapps 请求对应一个 Event，电视回推时 set
        self._response_event: asyncio.Event | None = None
        # 串行化请求，避免多处同时刷新时互相等待对方的 Event
        self._request_lock = asyncio.Lock()

    # ────────────────────────── 对外属性 ──────────────────────────

    @property
    def apps(self) -> list[dict]:
        """当前缓存的应表列表（浅拷贝，调用方可安全遍历）."""
        return list(self._apps)

    @property
    def has_apps(self) -> bool:
        """是否已经拿到过应用列表."""
        return bool(self._apps)

    @property
    def last_updated(self) -> datetime | None:
        """最近一次收到有效应用列表的时间（UTC），从未收到过为 None."""
        return self._last_updated

    @property
    def from_cache(self) -> bool:
        """当前展示的列表是否来自本地缓存（即本次启动还没拿到电视回推）."""
        return self._from_cache

    # ────────────────────────── 本地缓存 ──────────────────────────

    async def async_load_cache(self) -> bool:
        """加载上一次成功获取的应用列表（HA 启动时调用，需在创建实体前完成）.

        Returns:
            True 表示成功恢复了非空缓存。
        """
        try:
            cached = await self._cache_store.async_load()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "[Apps] %s 读取本地应用缓存失败: %s", self._device_id, err
            )
            return False

        raw_apps = cached.get("apps") if isinstance(cached, dict) else None
        if not isinstance(raw_apps, list):
            return False

        # 图标文件可能已被手动删除，缺失时丢弃 URL 让卡片退回 button 样式
        existing_icons = await self._hass.async_add_executor_job(
            self._list_icon_files_sync
        )
        apps: list[dict] = []
        for raw in raw_apps:
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name") or "").strip()
            package = str(raw.get("package") or "").strip()
            if not name or not package:
                continue
            icon_url = raw.get("icon_url")
            if not isinstance(icon_url, str) or not icon_url:
                icon_url = None
            elif _icon_filename(package) not in existing_icons:
                icon_url = None
            apps.append({"name": name, "package": package, "icon_url": icon_url})

        if not apps:
            return False

        self._apps = apps
        self._signature = self._build_signature(apps)
        saved_at = cached.get("saved_at") if isinstance(cached, dict) else None
        self._last_updated = dt_util.parse_datetime(saved_at) if isinstance(
            saved_at, str
        ) else None
        self._from_cache = True
        # 恢复图标登记，卸载应用后的定向清理对缓存里的条目依然有效
        self._written_icons = {_icon_filename(app["package"]) for app in apps}
        _LOGGER.info(
            "[Apps] %s 已从本地缓存恢复应用列表，共 %s 个（最后成功获取于 %s）",
            self._device_id,
            len(apps),
            saved_at or "未知",
        )
        return True

    async def _async_save_cache(self) -> None:
        """把当前应用列表写入本地缓存（仅在内容变化或首次恢复后调用）."""
        payload = {
            "device_id": self._device_id,
            "saved_at": dt_util.utcnow().isoformat(timespec="seconds"),
            "apps": [
                {
                    "name": app["name"],
                    "package": app["package"],
                    "icon_url": app.get("icon_url"),
                }
                for app in self._apps
            ],
        }
        try:
            await self._cache_store.async_save(payload)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "[Apps] %s 写入本地应用缓存失败: %s", self._device_id, err
            )

    def _list_icon_files_sync(self) -> set[str]:
        """列出已落盘的图标文件名（线程池执行，目录不存在时返回空集）."""
        try:
            return {path.name for path in self._icon_dir.iterdir() if path.is_file()}
        except OSError:
            return set()

    # ────────────────────────── 发布通道 ──────────────────────────

    def set_publisher(self, publisher: Publisher | None) -> None:
        """注入 MQTT 发布函数（TVMQTTClient.publish），断连时传 None 清空."""
        self._publisher = publisher

    # ────────────────────────── 订阅者 ──────────────────────────

    def register_listener(self, listener: Callable[[], None]) -> None:
        """注册应用列表变化回调."""
        if listener not in self._listeners:
            self._listeners.append(listener)

    def unregister_listener(self, listener: Callable[[], None]) -> None:
        """注销回调（实体卸载时调用，避免持有已销毁实体）."""
        if listener in self._listeners:
            self._listeners.remove(listener)

    def _notify_listeners(self) -> None:
        """逐个通知订阅者；单个订阅者异常不影响其他订阅者."""
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001
                _LOGGER.exception(
                    "[Apps] 应用列表回调执行失败: %s", self._device_id
                )

    # ────────────────────────── 请求 / 下发 ──────────────────────────

    async def async_request_apps(
        self,
        attempts: int = APP_LIST_ATTEMPTS,
        timeout: float = APP_LIST_TIMEOUT,
    ) -> bool:
        """向电视请求应用列表并等待回推.

        每次请求发一条 getapps，等待 timeout 秒；超时则重试，全部失败返回 False。
        返回 True 表示本轮请求收到了电视回推（不代表列表非空——空列表也是有效应答）。

        Args:
            attempts: 最多请求几次。
            timeout: 单次等待回推的秒数。
        """
        if self._publisher is None:
            _LOGGER.warning(
                "[Apps] %s 的 MQTT 通道尚未就绪，跳过本次应用列表请求", self._device_id
            )
            return False

        async with self._request_lock:
            event = asyncio.Event()
            self._response_event = event
            try:
                for attempt in range(1, attempts + 1):
                    _LOGGER.info(
                        "[Apps] 第 %s/%s 次请求应用列表: %s",
                        attempt, attempts, MQTT_TOPIC_GETAPPS,
                    )
                    await self._publisher(MQTT_TOPIC_GETAPPS, MQTT_GETAPPS_PAYLOAD)
                    try:
                        await asyncio.wait_for(event.wait(), timeout=timeout)
                        _LOGGER.info(
                            "[Apps] %s 已回推应用列表，共 %s 个",
                            self._device_id, len(self._apps),
                        )
                        return True
                    except asyncio.TimeoutError:
                        _LOGGER.warning(
                            "[Apps] %s 在 %s 秒内未回推应用列表", self._device_id, timeout
                        )
                return False
            finally:
                self._response_event = None

    async def async_launch_app(
        self,
        target: str,
        launch_type: str = APP_LAUNCH_TYPE_AUTO,
    ) -> bool:
        """向电视下发启动应用指令.

        Args:
            target: 应用名或包名（本期不支持深链）。
            launch_type: auto / package；auto 时先按应用名匹配包名。

        Returns:
            True 表示已交付 MQTT 发布。
        """
        if self._publisher is None:
            _LOGGER.error(
                "[Apps] %s 的 MQTT 通道未就绪，无法启动应用 %s", self._device_id, target
            )
            return False

        resolved_type, resolved_id = self.resolve_launch_target(target, launch_type)
        payload = json.dumps(
            {"type": resolved_type, "id": resolved_id},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        _LOGGER.info(
            "[Apps] 启动应用: topic=%s payload=%s", MQTT_TOPIC_LAUNCHAPP, payload
        )
        await self._publisher(MQTT_TOPIC_LAUNCHAPP, payload)
        return True

    def resolve_launch_target(
        self, target: str, launch_type: str = APP_LAUNCH_TYPE_AUTO
    ) -> tuple[str, str]:
        """把用户输入解析成 launchapp 的 (type, id).

        - 显式指定 package → 按显式值下发（优先级最高）
        - auto 时命中应用名 → 用该应用的包名
        - auto 且未命中 → 原样当包名下发
        本期只下发 type=package，不支持深链（type=uri）。
        """
        if launch_type == APP_LAUNCH_TYPE_PACKAGE:
            return APP_LAUNCH_TYPE_PACKAGE, target
        app = self.find_app(target)
        if app is not None:
            return APP_LAUNCH_TYPE_PACKAGE, app["package"]
        return APP_LAUNCH_TYPE_PACKAGE, target

    def find_app(self, key: str) -> dict | None:
        """按包名或显示名查找应用."""
        for app in self._apps:
            if app["package"] == key:
                return app
        for app in self._apps:
            if app["name"] == key:
                return app
        return None

    # ────────────────────────── 接收电视回推 ──────────────────────────

    async def async_handle_message(self, topic: str, payload: str) -> bool:
        """处理电视推送的消息；命中应用列表 topic 时刷新缓存.

        回推格式为 {"type": "0"|"1", "apps": [...]}：
          - type=0：电视声明应用无更新（不带 apps），只刷新心跳时间，
            保留现有列表、不通知订阅者，等同"请求得到了应答但内容没变"；
          - type=1（或 type 缺失）：携带全量列表，按签名判断是否真的变化。

        Args:
            topic: 消息 topic（由 TVMQTTClient 解出）。
            payload: 消息正文（UTF-8 文本）。

        Returns:
            True 表示这条消息被本模块消费。
        """
        if not self._is_apps_topic(topic):
            return False

        app_type, apps = await self._parse_payload(payload)
        if apps is None:
            # 解析失败也算"已消费"，避免上层继续当作未知消息处理
            if app_type == APP_PUSH_TYPE_UNCHANGED:
                # type=0：应用无更新，只刷新心跳，保持列表不变
                self._last_updated = dt_util.utcnow()
                _LOGGER.debug(
                    "[Apps] %s 电视端回推 type=0：应用无更新", self._device_id
                )
            elif app_type is not None:
                _LOGGER.warning(
                    "[Apps] %s 回推 type=%s 但未携带有效 apps 数组，保留现有列表",
                    self._device_id, app_type,
                )
            else:
                # JSON 非法：不算有效应答，不唤醒等待中的请求（让其走重试）
                return True
            if self._response_event is not None:
                self._response_event.set()
            return True

        if not apps and self._apps:
            # 空列表视为"本次未获取成功"：保留已有列表（可能是本地缓存），
            # 否则一次异常回推就会把仪表盘宫格清成"尚未上报"占位。
            _LOGGER.warning(
                "[Apps] %s 回推了空应用列表，保留现有 %s 个应用不做覆盖",
                self._device_id,
                len(self._apps),
            )
            if self._response_event is not None:
                self._response_event.set()
            return True

        signature = self._build_signature(apps)
        unchanged = signature == self._signature
        from_cache = self._from_cache
        self._apps = apps
        self._signature = signature
        self._last_updated = dt_util.utcnow()
        self._from_cache = False

        # 无论内容是否变化，都要唤醒等待中的请求（否则请求方会白等一轮超时）
        if self._response_event is not None:
            self._response_event.set()

        if unchanged:
            # 内容没变：仍然落一次缓存（覆盖"启动时用的是缓存"这一状态，
            # 让 saved_at 反映电视的真实最近成功时间）
            if from_cache:
                self._hass.async_create_task(self._async_save_cache())
            _LOGGER.debug("[Apps] %s 应用列表无变化，跳过通知", self._device_id)
            return True

        _LOGGER.info(
            "[Apps] %s 应用列表已更新，共 %s 个: %s",
            self._device_id,
            len(apps),
            ", ".join(app["name"] for app in apps[:10]) + (" ..." if len(apps) > 10 else ""),
        )
        # 列表变了：清理已卸载应用遗留的图标文件（空列表不动，避免瞬时空白误删），
        # 并落盘供下次启动/获取失败时回退使用（不阻塞消息处理）
        if apps:
            await self._async_prune_icons(apps)
            self._hass.async_create_task(self._async_save_cache())
        self._notify_listeners()
        return True

    @staticmethod
    def _is_apps_topic(topic: str) -> bool:
        """判断 topic 是否为应用列表回推（兼容电视端带 device_id 的变体）."""
        if topic == MQTT_TOPIC_APPS:
            return True
        parts = topic.rstrip("/").split("/")
        # 契约 topic: /hisense_home_ha/smart_box/homelink/data/apps
        # 变体只需满足"末段是 apps 且仍在 /hisense_home_ha/smart_box 子树下"，
        # 不锁死 device_id 插在第几段。
        return (
            len(parts) >= 6
            and parts[0] == ""
            and parts[1] == "hisense_home_ha"
            and parts[2] == "smart_box"
            and parts[-1] == "apps"
        )

    async def _parse_payload(
        self, payload: str
    ) -> tuple[str | None, list[dict] | None]:
        """解析 {"type": "0"|"1", "apps": [...]}，并把图标落盘成可被 /local/ 引用的 URL.

        返回值 (app_type, apps)：
          - (None, None)：payload 非法（JSON 错误 / 不是对象 / 既无 type 也缺 apps）；
          - ("0", None)：电视声明应用无更新，不携带 apps 字段；
          - (type, [...])：携带应用列表；type 缺失时按全量处理（兼容旧格式）。
        条目缺少 name 或 package 时丢弃该条并记警告，其余条目继续保留。
        """
        try:
            data = json.loads(payload)
        except (ValueError, TypeError) as err:
            _LOGGER.warning(
                "[Apps] 应用列表 JSON 解析失败 (%s): %.200s", err, payload
            )
            return None, None

        if not isinstance(data, dict):
            _LOGGER.warning("[Apps] 应用列表 payload 不是对象: %.200s", payload)
            return None, None

        raw_type = data.get("type")
        app_type = None if raw_type is None else (str(raw_type).strip() or None)
        if app_type not in (None, APP_PUSH_TYPE_UNCHANGED, APP_PUSH_TYPE_FULL):
            # 未知 type 不阻断解析：按"携带列表即全量"处理，便于电视端后续扩枚举
            _LOGGER.warning(
                "[Apps] %s 未知的回推 type=%s，按全量列表处理",
                self._device_id, app_type,
            )

        if app_type == APP_PUSH_TYPE_UNCHANGED:
            # 契约上 type=0 不带 apps。万一电视端实现成 {"type":"0","apps":[]}，
            # 也不能当成"列表被清空"去覆盖缓存和重写仪表盘，一律按无更新处理。
            if data.get("apps"):
                _LOGGER.warning(
                    "[Apps] %s 回推 type=0 却携带 apps，按无更新忽略",
                    self._device_id,
                )
            return app_type, None

        raw_apps = data.get("apps")
        if not isinstance(raw_apps, list):
            _LOGGER.warning("[Apps] 应用列表缺少 apps 数组: %.200s", payload)
            return app_type, None

        apps: list[dict] = []
        for raw in raw_apps:
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name") or "").strip()
            package = str(raw.get("package") or "").strip()
            if not name or not package:
                _LOGGER.warning("[Apps] 跳过缺少 name/package 的条目: %.120s", raw)
                continue
            apps.append(
                {
                    "name": name,
                    "package": package,
                    "icon_url": await self._async_save_icon(package, raw.get("icon")),
                }
            )
        return app_type, apps

    def _build_signature(self, apps: list[dict]) -> str:
        """按 name/package/icon_url 生成内容签名，用于判断列表是否真的变了."""
        digest = hashlib.sha256()
        for app in apps:
            digest.update(
                f"{app['package']}|{app['name']}|{app.get('icon_url') or ''}\n".encode()
            )
        return digest.hexdigest()

    # ────────────────────────── 图标落盘 ──────────────────────────

    async def _async_save_icon(self, package: str, raw_icon: object) -> str | None:
        """把单张图标写入 www 目录（在线程池执行，避免阻塞事件循环）."""
        if not isinstance(raw_icon, str) or not raw_icon.strip():
            return None
        url = await self._hass.async_add_executor_job(
            self._save_icon_sync, package, raw_icon
        )
        if url is not None:
            # 记录本管理器写过的文件，供卸载应用后的定向清理使用
            self._written_icons.add(_icon_filename(package))
        return url

    async def _async_prune_icons(self, apps: list[dict]) -> None:
        """删除已卸载应用遗留的图标文件.

        只处理本管理器写过的文件（见 _written_icons），多台电视共用同一个
        www/hisense_home/apps 目录时不会误删其它电视的图标。
        写失败/删失败只记日志，不影响应用列表本身。
        """
        valid = {_icon_filename(app["package"]) for app in apps}
        stale = self._written_icons - valid
        if not stale:
            return
        removed = await self._hass.async_add_executor_job(
            self._prune_icons_sync, stale
        )
        self._written_icons -= stale
        if removed:
            _LOGGER.info(
                "[Apps] %s 已清理 %s 个卸载应用的图标: %s",
                self._device_id, len(removed), ", ".join(sorted(removed)),
            )

    def _prune_icons_sync(self, filenames: set[str]) -> list[str]:
        """在线程池里删除图标文件，返回实际删除的文件名列表."""
        removed: list[str] = []
        for filename in filenames:
            path = self._icon_dir / filename
            try:
                path.unlink()
                removed.append(filename)
            except FileNotFoundError:
                pass
            except OSError as err:
                _LOGGER.warning("[Apps] 删除图标 %s 失败: %s", path, err)
        return removed

    def _save_icon_sync(self, package: str, raw_icon: str) -> str | None:
        """解码 base64 并写入 www 目录，返回带内容哈希的 /local/ URL.

        说明：
          - 写失败只丢图标（卡片回退成 mdi 图标），不影响应用列表本身；
          - URL 带 ?v=<内容哈希>，图标变了浏览器不会继续用旧缓存。
        """
        encoded = raw_icon.strip()
        for prefix in _DATA_URL_PREFIXES:
            if encoded.startswith(prefix):
                encoded = encoded[len(prefix):]
                break
        # 去掉换行/空格（部分端会用 76 列折行的 base64）
        encoded = "".join(encoded.split())

        try:
            icon_bytes = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as err:
            _LOGGER.warning("[Apps] %s 的图标 base64 解码失败: %s", package, err)
            return None

        filename = _icon_filename(package)
        path = self._icon_dir / filename
        try:
            self._icon_dir.mkdir(parents=True, exist_ok=True)
            if not path.exists() or path.read_bytes() != icon_bytes:
                path.write_bytes(icon_bytes)
        except OSError as err:
            _LOGGER.warning("[Apps] 写入图标 %s 失败: %s", path, err)
            return None

        version = hashlib.sha256(icon_bytes).hexdigest()[:8]
        return f"{APP_ICON_URL_PREFIX}/{filename}?v={version}"
