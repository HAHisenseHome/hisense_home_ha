"""TV Control Remote platform.

本模块实现了 hi_home 集成的遥控器平台（Remote Platform）：
  - TVRemote：HA RemoteEntity 实体，对接 mqtt.TVMQTTClient，将连接状态映射
    为实体 available 属性，并对外提供 send_command 服务接口。

MQTT 连接能力（TLS、连接参数、订阅、断连检测）由 mqtt.py 提供，
本模块只负责实体生命周期与重连策略。

连接状态流转：
  初始 offline → async_added_to_hass 触发后台连接 → 连接成功 online
  → 消息监听器检测到断连 → offline → 周期重连直到恢复 online
"""
import asyncio
import logging

from homeassistant.components.remote import RemoteEntity, RemoteEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    APP_LIST_POLL_INTERVAL,
    APP_LIST_TIMEOUT,
    CONF_ADD_TO_DASHBOARD,
    CONF_DASHBOARD_ID,
    CONF_DEVICE_ID,
    CONF_HOST,
    CONF_MQTT_PASSWORD,
    CONF_MQTT_USERNAME,
    CONF_NEW_VIEW_PATH,
    CONF_NEW_VIEW_TITLE,
    CONF_VIEW_PATH,
    DOMAIN,
    KEY_POWER,
    MQTT_RECONNECT_INTERVAL,
    PENDING_DASHBOARD_DEVICES,
)
from .apps import AppListManager
from .dashboard import (
    CARD_EXISTS,
    DASHBOARD_EXISTS,
    DASHBOARD_NEW_ID,
    DASHBOARD_NEW_URL_PATH,
    DASHBOARD_NEW_VIEW_PATH,
    RECORD_STATE_CREATED,
    RECORD_STATE_DISMISSED,
    VIEW_EXISTS,
    async_create_remote_dashboard_card,
    async_get_state_store,
    async_inspect_dashboard_card,
    async_migrate_orphan_lovelace_storage,
    build_dashboard_url_path,
)
from .discovery import async_find_homelink_host
from .mqtt import TVMQTTClient

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """HA 平台入口：为每个配置项创建一个 TVRemote 实体.

    HA 在加载 remote 平台时调用此函数，从 hass.data 取出已由
    config_flow 写入的配置数据，构造 TVRemote 并注册到 HA 实体注册表。
    """
    data = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([TVRemote(entry, data)])


class TVRemote(RemoteEntity):
    """HA RemoteEntity：代表一台通过 MQTT 控制的智能电视.

    职责：
      - 管理 TVMQTTClient 的生命周期（创建 / 连接 / 断开）。
      - 将 MQTT 连接状态映射为 HA 实体的 available 属性，
        available=True 对应 online，False 对应 offline。
      - 对外暴露 send_command 服务，将按键名称通过 MQTT 发送给电视。
      - 维护周期性重连后台 Task，在连接断开后自动恢复。

    状态机：
      offline(初始) → 后台连接 → online
                ↑                    |
                └── 断连回调 ← 消息监听器检测到断连
      重连 Task 持续尝试 connect，成功后回到 online。
    """

    # 实体名称从 entry.title 读取，遵循 HA 命名规范
    _attr_has_entity_name = True
    # 不支持 turn_on（硬件限制：无法远程开机），turn_off 发送 KEY_POWER
    _attr_supported_features = RemoteEntityFeature(0)

    def __init__(self, entry: ConfigEntry, data: dict) -> None:
        """初始化 TV 遥控器实体.

        Args:
            entry: HA 配置项，提供 entry_id、title 等元信息。
            data:  由 config_flow 填充的运行时数据字典，包含主机、端口、
                   MQTT 认证信息、command_topic 等。
        """
        self._entry = entry
        self._device_id = data[CONF_DEVICE_ID]
        # command_topic：发送按键指令的 MQTT Topic，由 config_flow 在配对时确定
        self._command_topic = data["command_topic"]
        # 应用列表管理器由 __init__.py 创建，与 remote 共用同一条 MQTT 连接
        self._app_manager: AppListManager | None = data.get("app_manager")

        # ── 创建 MQTT 客户端 ──
        # 认证信息由用户在 config_flow 中输入 PIN 码后派生，固定使用 TLS 加密
        host = data[CONF_HOST]
        port = data["port"]
        mqtt_username = data[CONF_MQTT_USERNAME]
        mqtt_password = data[CONF_MQTT_PASSWORD]
        self._mqtt_client = TVMQTTClient(
            host, port, self._device_id,
            mqtt_username, mqtt_password,
            # 断连回调：连接丢失时通知本实体更新状态并启动重连
            on_disconnected=self._on_mqtt_disconnected,
            # 消息回调：把电视回推的应用列表交给 AppListManager 解析缓存
            on_message=(
                self._app_manager.async_handle_message
                if self._app_manager is not None
                else None
            ),
        )
        if self._app_manager is not None:
            # 注入发布通道，让管理器能发 getapps / launchapp
            self._app_manager.set_publisher(self._mqtt_client.publish)

        # ── HA 实体属性 ──
        self._attr_name = entry.title          # 实体显示名称
        self._attr_unique_id = f"{DOMAIN}_{self._device_id}"  # 全局唯一 ID
        self._attr_available = False           # 初始为离线，连接成功后由 _set_available 更新

        # 周期重连后台 Task 的引用，None 表示当前无重连任务在运行
        self._reconnect_task: asyncio.Task | None = None
        # 用于唤醒重连循环的事件，断开或 broker 恢复时 set，让循环立即重试
        self._reconnect_event: asyncio.Event | None = None
        # 应用列表轮询 Task 的引用（电视端增删应用不会主动推送，靠定时补拉）
        self._apps_poll_task: asyncio.Task | None = None

    async def async_added_to_hass(self) -> None:
        """实体注册到 HA 后的初始化钩子.

        HA 完成实体注册后调用此方法，适合在此发起网络连接。

        关键设计：使用 hass.loop.create_task 而非 hass.async_create_task。
          - hass.async_create_task 创建的 Task 会被 HA 启动流程追踪，
            HA 会等待所有追踪 Task 完成后才进入下一启动阶段。
          - TLS 握手 + MQTT 连接可能耗时数秒（电视未开机时甚至会超时），
            若使用 async_create_task，会阻塞整个 HA 启动流程。
          - 使用 loop.create_task 创建"游离 Task"，HA 不追踪它，
            连接过程完全在后台进行，不影响 HA 启动速度。
        """
        # 将实体引用存入 hass.data，__init__.py 中的服务处理函数通过此引用调用 send_command
        self.hass.data[DOMAIN][self._entry.entry_id]["entity"] = self

        # 后台启动连接，不阻塞 HA 启动流程（见上方设计说明）
        self.hass.loop.create_task(self._async_connect())

        # 应用列表定时补拉：电视端新增/卸载应用不会通知 HA，只能轮询
        self._start_apps_poll_task()

        # 绑定成功后自动在默认仪表盘创建遥控器卡片（仅首次）
        self.hass.loop.create_task(self._async_ensure_dashboard_card())

    async def _async_connect(self) -> None:
        """后台连接 MQTT Broker 的协程.

        连接成功：更新实体为 online。
        连接失败：更新为 offline 并启动周期重连 Task，
                  等待 MQTT_RECONNECT_INTERVAL 秒后重试。
        """
        connected = await self._try_connect()

        if connected:
            _LOGGER.info(
                "Connected to TV MQTT broker at %s:%s for %s",
                self._mqtt_client._host, self._mqtt_client._port, self._device_id,
            )
            self._set_available(True)
            # 建连后主动拉一次应用列表（拿不到只影响展示，不影响遥控）
            self.hass.loop.create_task(self._async_request_apps())
            # 顺带握手一次电视端加密 deviceId（仅记录与排障，不参与路由）
            self.hass.loop.create_task(self._async_request_tv_device_id())
        else:
            _LOGGER.warning(
                "Failed to connect to TV MQTT broker at %s:%s for %s, will retry in %ss",
                self._mqtt_client._host, self._mqtt_client._port,
                self._device_id, MQTT_RECONNECT_INTERVAL,
            )
            self._set_available(False)
            # 连接失败，启动后台重连循环
            self._start_reconnect_task()

    async def _async_request_apps(self) -> None:
        """建连/重连成功后主动请求一次应用列表.

        由 loop.create_task 驱动，不阻塞实体就绪；失败仅记日志。
        """
        if self._app_manager is None:
            return
        await self._app_manager.async_request_apps()

    async def _async_request_tv_device_id(self) -> None:
        """向电视请求加密 deviceId 并缓存.

        新指令集的 topic 都不含 device_id，这个值只用于日志、实体属性与排障，
        因此拿不到只记日志，不影响遥控与应用列表链路。
        """
        tv_device_id = await self._mqtt_client.async_request_device_id()
        if not tv_device_id:
            return

        entry_data = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id)
        if isinstance(entry_data, dict):
            entry_data["tv_device_id"] = tv_device_id
        # 让新属性立刻出现在实体状态里（实体尚未完成注册时跳过）
        if self.entity_id:
            self.async_write_ha_state()

    # ────────────────────────── 应用列表轮询 ──────────────────────────

    def _start_apps_poll_task(self) -> None:
        """启动应用列表轮询 Task（幂等，重复调用不会创建多个）."""
        if self._app_manager is None:
            return
        if self._apps_poll_task and not self._apps_poll_task.done():
            return
        self._apps_poll_task = self.hass.loop.create_task(
            self._async_apps_poll_loop()
        )

    def _cancel_apps_poll_task(self) -> None:
        """取消应用列表轮询 Task（实体卸载时调用）."""
        if self._apps_poll_task and not self._apps_poll_task.done():
            self._apps_poll_task.cancel()
        self._apps_poll_task = None

    async def _async_apps_poll_loop(self) -> None:
        """每隔 APP_LIST_POLL_INTERVAL 秒拉一次应用列表.

        背景：电视端只在 HA 请求时回推 apps，新增/卸载应用不会主动上报，
        导致仪表盘上的应用宫格长期停在旧列表。这里做定时补拉：
          - 仅在 MQTT 已连接时发请求，避免电视关机时把 publish 的
            重连兜底路径拖成每分钟一次 TLS 握手；
          - 单次只发 1 条 getapps、不重试，尽量轻量；
          - 内容没变时 AppListManager 不会通知订阅者，因此不会写实体
            状态、也不会重写仪表盘，开销仅一次 MQTT 往返。
        """
        _LOGGER.info(
            "[Apps] %s 已启动应用列表轮询（每 %s 秒一次）",
            self._device_id, APP_LIST_POLL_INTERVAL,
        )
        while True:
            try:
                await asyncio.sleep(APP_LIST_POLL_INTERVAL)
                if not self._mqtt_client.connected:
                    _LOGGER.debug(
                        "[Apps] %s 轮询跳过：MQTT 未连接", self._device_id
                    )
                    continue
                await self._app_manager.async_request_apps(
                    attempts=1, timeout=APP_LIST_TIMEOUT
                )
            except asyncio.CancelledError:
                _LOGGER.debug("[Apps] %s 应用列表轮询已停止", self._device_id)
                return
            except Exception:  # noqa: BLE001
                # 单轮失败不影响下一轮，避免任务静默退出
                _LOGGER.exception(
                    "[Apps] %s 应用列表轮询出错", self._device_id
                )

    async def _async_probe_dashboard_target(
        self,
        dashboard_id: str | None,
        view_path: str | None,
        allow_dismissed: bool = True,
    ) -> tuple[str, str] | None:
        """无落地记录时探测目标仪表盘，决定「跳过」还是要继续写卡.

        老版本只把写入结果记在内存（entry_data["dashboard_created"]）里，重启即
        丢，所以升级后的首次启动会走到这里。此时仅凭「记录为空」无法区分
        「首次写入」与「用户已经删过卡片」，只能去看仪表盘的真实状态：

          - 目标视图里还有本实体的遥控器 section → 之前就写过，
                                                    补记 created 后跳过；
          - 盘和视图都在、但没有该 section       → 用户主动删了卡片，
                                                    记 dismissed 后跳过；
          - 盘不存在                             → 首次绑定（或用户把盘删了），
                                                    返回 None 让调用方建盘写卡。

        Args:
            allow_dismissed: 是否允许把「盘和视图都在、但没有卡片」判成用户
                删卡。刚绑定后首次加载传 False：此时卡片缺失通常是旧缓存被清
                或上次写入未完，应当写卡；重启场景仍传 True 保持原语义。

        Returns:
            (url_path, state)：命中上述判定，按该状态落记录并结束本次写入；
            None：目标盘里没有可判定的事实，按原流程建盘/写卡。
        """
        entity_id = self.entity_id

        if dashboard_id == DASHBOARD_NEW_ID:
            device_id = self._entry.data.get(CONF_DEVICE_ID)
            target = build_dashboard_url_path(device_id)
            # 旧版本固定写 /tv-remote，存量条目升级后仍优先复用那里的卡片
            probe_targets = [target]
            if target != DASHBOARD_NEW_URL_PATH:
                probe_targets.append(DASHBOARD_NEW_URL_PATH)

            dismissed_url_path: str | None = None
            for url_path in probe_targets:
                info = await async_inspect_dashboard_card(
                    self.hass, url_path, entity_id, DASHBOARD_NEW_VIEW_PATH
                )
                if info[CARD_EXISTS]:
                    _LOGGER.info(
                        "[Dashboard] %s 的遥控器卡片已在仪表盘 %s 中，"
                        "补记落地结果后跳过写入",
                        entity_id, url_path,
                    )
                    return url_path, RECORD_STATE_CREATED
                if info[DASHBOARD_EXISTS] and info[VIEW_EXISTS]:
                    dismissed_url_path = url_path

            if dismissed_url_path is not None and allow_dismissed:
                _LOGGER.info(
                    "[Dashboard] 仪表盘 %s 的 %s 视图里已没有 %s 的卡片，"
                    "视为用户主动删除，不再补回（如需恢复请重新添加该设备）",
                    dismissed_url_path, DASHBOARD_NEW_VIEW_PATH, entity_id,
                )
                return dismissed_url_path, RECORD_STATE_DISMISSED
            return None

        if dashboard_id is None:
            # 老条目「写进所有仪表盘」的形态：没有唯一目标可判定，保持原逻辑
            return None

        # 写进用户指定的已有仪表盘：盘还在就当作首次写入，盘没了说明用户删了
        info = await async_inspect_dashboard_card(
            self.hass, dashboard_id, entity_id, view_path
        )
        if info[CARD_EXISTS]:
            _LOGGER.info(
                "[Dashboard] %s 的遥控器卡片已在仪表盘 %s 中，"
                "补记落地结果后跳过写入",
                entity_id, dashboard_id,
            )
            return dashboard_id, RECORD_STATE_CREATED
        if not info[DASHBOARD_EXISTS]:
            _LOGGER.info(
                "[Dashboard] 目标仪表盘 %s 已不存在，不再为 %s 写入卡片",
                dashboard_id, entity_id,
            )
            return dashboard_id, RECORD_STATE_DISMISSED
        return None

    async def _async_ensure_dashboard_card(self) -> None:
        """首次加载时，按用户在 config_flow 中的选择创建遥控器卡片.

        重启后是否要动仪表盘，完全由 .storage 里的落地记录决定：
          - 有记录 → 一律跳过。卡片/仪表盘被用户删掉也不补，想恢复就删条目
            重新添加；
          - 无记录（老版本升级上来）→ 先探测目标盘里有没有本实体的卡片，
            有就补记一条 created，盘和视图都在但卡片不在就记 dismissed，
            只有盘不存在时才真正建盘写卡。
        """
        try:
            entry_data = self.hass.data[DOMAIN][self._entry.entry_id]
            _LOGGER.info(
                "[Dashboard] _async_ensure_dashboard_card 启动: entity=%s, "
                "dashboard_created=%s, add_to_dashboard=%s, dashboard_id=%s",
                self.entity_id,
                entry_data.get("dashboard_created"),
                self._entry.data.get(CONF_ADD_TO_DASHBOARD),
                self._entry.data.get(CONF_DASHBOARD_ID),
            )
            if entry_data.get("dashboard_created"):
                _LOGGER.info("[Dashboard] %s 卡片已创建过，跳过", self.entity_id)
                return

            # 等待 entity_id 稳定注册，同时给 Lovelace 完成加载的时间。
            await asyncio.sleep(3)

            add_to_dashboard = self._entry.data.get(CONF_ADD_TO_DASHBOARD, False)
            if not add_to_dashboard:
                _LOGGER.info(
                    "[Dashboard] 用户选择不添加 %s 的遥控器卡片", self.entity_id
                )
                entry_data["dashboard_created"] = True
                return

            dashboard_id = self._entry.data.get(CONF_DASHBOARD_ID)
            view_path = self._entry.data.get(CONF_VIEW_PATH)
            new_view_title = self._entry.data.get(CONF_NEW_VIEW_TITLE)
            new_view_path = self._entry.data.get(CONF_NEW_VIEW_PATH)

            # 修复 0.9.8 及更早版本的落盘文件名缺陷：那些版本把新建的仪表盘
            # 配置写进 .storage/lovelace.<url_path>，而 HA 读的是
            # .storage/lovelace.<id>，于是重启后该仪表盘变空。落地记录里可能
            # 早已写了 created（所以不会再重写卡片），迁移必须放在读记录之前，
            # 与「要不要写卡片」无关。
            migrate_target = dashboard_id
            if dashboard_id == DASHBOARD_NEW_ID:
                migrate_target = build_dashboard_url_path(
                    self._entry.data.get(CONF_DEVICE_ID)
                )
            if migrate_target and migrate_target != DASHBOARD_NEW_ID:
                await async_migrate_orphan_lovelace_storage(
                    self.hass, str(migrate_target)
                )

            # 重启后是否要动仪表盘，只看 .storage 里的落地记录（不分条目形态）：
            # 有记录就跳过；无记录则先探测目标盘，避免把用户删掉的卡片写回去。
            state_store = async_get_state_store(self.hass)

            async def _record_dashboard_result(
                url_path: str | None, state: str
            ) -> None:
                """落一条落地记录，并标记本次启动不再处理该条目."""
                entry_data["dashboard_created"] = True
                entry_data["remote_entity_id"] = self.entity_id
                try:
                    await state_store.async_set(
                        self._entry.entry_id,
                        {
                            "url_path": url_path,
                            "view_path": view_path or DASHBOARD_NEW_VIEW_PATH,
                            "entity_id": self.entity_id,
                            "state": state,
                        },
                    )
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.warning(
                        "[Dashboard] 写入 %s 的落地记录失败: %s",
                        self._entry.entry_id, exc,
                    )

            # 有记录就永不再写：卡片被删、盘被删都不补回
            record = await state_store.async_get(self._entry.entry_id)
            if record is not None:
                entry_data["dashboard_created"] = True
                entry_data["remote_entity_id"] = self.entity_id
                _LOGGER.info(
                    "[Dashboard] %s 已有落地记录（state=%s, url_path=%s），"
                    "跳过；卡片被删除也不会自动补回，如需恢复请重新添加该设备",
                    self.entity_id,
                    record.get("state") or RECORD_STATE_CREATED,
                    record.get("url_path"),
                )
                return

            # 无记录：先探目标盘的真实状态，区分首次写入与用户已删卡。
            # 刚绑定（配置流刚创建的条目）不允许按「用户已删卡」判定，否则
            # 目标盘里因为清理旧版缓存而少了卡片时，会直接记 dismissed 永不写入。
            pending_devices = self.hass.data.get(DOMAIN, {}).get(
                PENDING_DASHBOARD_DEVICES
            )
            device_id = self._entry.data.get(CONF_DEVICE_ID)
            fresh_bind = bool(pending_devices and device_id in pending_devices)
            if fresh_bind:
                pending_devices.discard(device_id)
                _LOGGER.info(
                    "[Dashboard] 新绑定首次加载（device=%s），不使用「用户已删卡」"
                    "推断，按首次写入处理",
                    device_id,
                )

            probe = await self._async_probe_dashboard_target(
                dashboard_id, view_path, allow_dismissed=not fresh_bind
            )
            if probe is not None:
                await _record_dashboard_result(*probe)
                return

            _LOGGER.info(
                "[Dashboard] 准备写入参数: dashboard_id=%s, view_path=%s, "
                "new_view_title=%s, new_view_path=%s",
                dashboard_id, view_path, new_view_title, new_view_path,
            )

            for attempt in range(3):
                _LOGGER.info(
                    "[Dashboard] 第 %s 次为 %s 创建卡片", attempt + 1, self.entity_id
                )
                used_url_path = await async_create_remote_dashboard_card(
                    self.hass,
                    self._entry,
                    self.entity_id,
                    self._attr_name or "电视",
                    dashboard_id=dashboard_id,
                    view_path=view_path,
                    new_view_title=new_view_title,
                    new_view_path=new_view_path,
                )
                _LOGGER.info(
                    "[Dashboard] 第 %s 次创建结果: url_path=%s",
                    attempt + 1, used_url_path,
                )
                if used_url_path:
                    await _record_dashboard_result(
                        used_url_path, RECORD_STATE_CREATED
                    )
                    _LOGGER.info(
                        "[Dashboard] %s 遥控器卡片创建成功", self.entity_id
                    )
                    return
                _LOGGER.warning("[Dashboard] 本次创建失败，10 秒后重试")
                await asyncio.sleep(10)

            _LOGGER.warning(
                "[Dashboard] 为 %s 创建遥控器卡片最终失败", self.entity_id
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.exception(
                "[Dashboard] _async_ensure_dashboard_card 异常: %s", exc
            )

    async def _try_connect(self) -> bool:
        """调用 TVMQTTClient.connect() 尝试建立连接.

        独立封装为方法，方便后续统一加调试日志或重试策略。

        超时策略说明：
          不在外层添加 asyncio.wait_for 超时，而是依赖 aiomqtt Client 的
          内部 timeout 参数（见 mqtt.build_connect_params）控制连接超时。
          原因：SSL 文件加载（线程池）+ TLS 握手的总耗时难以精确预估，
          外层固定超时容易在慢速网络上误判为失败，造成反复重连。
        """
        connected = await self._mqtt_client.connect()
        return connected

    @callback
    def _on_mqtt_disconnected(self) -> None:
        """MQTT 连接断开的回调函数.

        由 TVMQTTClient._listen_messages 在检测到连接异常时调用。
        使用 @callback 装饰器表示此函数在 HA 事件循环线程中同步执行（非协程），
        内部不能有 await，适合做状态更新和启动新 Task。

        处理逻辑：
          1. 将实体标记为 offline，触发 HA 界面更新。
          2. 启动周期重连 Task，尝试恢复连接。
        """
        _LOGGER.warning(
            "MQTT disconnected for %s, updating entity to offline",
            self._device_id,
        )
        self._set_available(False)
        self._start_reconnect_task()

    @callback
    def _set_available(self, available: bool) -> None:
        """更新实体可用状态并通知 HA 刷新界面.

        使用 @callback 装饰器，在 HA 事件循环线程中同步调用。
        只在状态真正发生变化时才调用 async_write_ha_state，避免无效刷新。

        Args:
            available: True 表示设备在线，False 表示离线。
        """
        if self._attr_available != available:
            self._attr_available = available
            # 通知 HA 状态机，触发前端界面和状态历史的更新
            self.async_write_ha_state()

    def _start_reconnect_task(self) -> None:
        """启动周期性重连后台 Task.

        幂等：若已有重连 Task 在运行，则通过 Event 唤醒它立即重试，
        而不是等 60 秒；只有没有运行时才创建新 Task。

        使用 hass.loop.create_task 创建游离 Task（同 async_added_to_hass 的理由）。
        """
        if self._reconnect_task and not self._reconnect_task.done():
            # 已有重连任务在运行，唤醒它立即尝试一次
            if self._reconnect_event is not None:
                self._reconnect_event.set()
            return
        self._reconnect_event = asyncio.Event()
        self._reconnect_task = self.hass.loop.create_task(self._async_reconnect_loop())

    def _cancel_reconnect_task(self) -> None:
        """取消正在运行的周期性重连 Task.

        在实体卸载（async_will_remove_from_hass）时调用，
        确保 HA 停止后不再有游离 Task 持续运行。
        """
        if self._reconnect_task and not self._reconnect_task.done():
            # 先唤醒再取消，避免任务卡在 Event.wait 中无法响应取消
            if self._reconnect_event is not None:
                self._reconnect_event.set()
            self._reconnect_task.cancel()
        self._reconnect_task = None
        self._reconnect_event = None

    async def _async_reconnect_loop(self) -> None:
        """周期性重连协程，直到连接恢复为止.

        循环逻辑：
          1. 主动 mDNS 扫描，找到电视当前 IP；若与配置项不同则更新 host 并触发 HA 重载。
          2. 尝试连接当前 host，成功则更新为 online 并退出循环。
          3. 失败则按指数退避等待，或被断开事件 / broker 恢复信号唤醒。

        退出条件：
          - 连接成功（return）。
          - Task 被外部 cancel（CancelledError → return）。
          - _mqtt_client.connected 变为 True（while 条件不满足，正常退出）。
          - mDNS 发现新 IP 并更新 config entry（HA 会卸载本实体并重新加载）。
        """
        attempt = 0
        event = self._reconnect_event
        if event is None:
            return

        while not self._mqtt_client.connected:
            delay = min(MQTT_RECONNECT_INTERVAL, 5)
            try:
                # 先主动扫描一次 mDNS，避免死守旧 IP。
                # 首次进入循环即扫描，无需等待，实现电视切网后快速恢复。
                # 发现实现由 discovery.py 统一提供，与绑定阶段的扫描同一套代码。
                new_host = await async_find_homelink_host(
                    self.hass, self._entry.data.get(CONF_DEVICE_ID)
                )
                current_host = self._entry.data[CONF_HOST]
                if new_host and new_host != current_host:
                    _LOGGER.warning(
                        "[重连扫描] 电视 IP 变化: %s -> %s, 更新配置并触发重载",
                        current_host, new_host,
                    )
                    self.hass.config_entries.async_update_entry(
                        self._entry,
                        data={**self._entry.data, CONF_HOST: new_host},
                    )
                    return  # config entry 更新后 HA 会重载该条目，新实体用新 IP 连接

                _LOGGER.info(
                    "Attempting reconnect to TV MQTT broker at %s:%s for %s",
                    self._mqtt_client._host, self._mqtt_client._port, self._device_id,
                )
                connected = await self._try_connect()
                if connected:
                    _LOGGER.info(
                        "Reconnected to TV MQTT broker at %s:%s for %s",
                        self._mqtt_client._host, self._mqtt_client._port, self._device_id,
                    )
                    self._set_available(True)
                    # 重连成功后同样补拉一次应用列表
                    self.hass.loop.create_task(self._async_request_apps())
                    self.hass.loop.create_task(self._async_request_tv_device_id())
                    return  # 重连成功，退出循环；消息监听器接管后续断连检测

                attempt += 1
                # 指数退避：5s, 10s, 20s, 40s... 最大 60s
                delay = min(MQTT_RECONNECT_INTERVAL, 5 * (2 ** (attempt - 1)))
                _LOGGER.warning(
                    "Reconnect failed to TV MQTT broker at %s:%s for %s, next retry in %ss or on broker restore",
                    self._mqtt_client._host, self._mqtt_client._port,
                    self._device_id, delay,
                )
            except asyncio.CancelledError:
                return
            except Exception as err:
                _LOGGER.exception(
                    "Unexpected error in reconnect loop for %s: %s", self._device_id, err
                )

            try:
                # 等待退避间隔，期间若 broker 恢复/断开/Task 取消则提前唤醒
                await asyncio.wait_for(event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                # 正常超时，进入下一轮
                pass
            except asyncio.CancelledError:
                return
            else:
                # 被事件唤醒（如 broker 重启后又断开），立即重试并回到短间隔
                event.clear()
                attempt = 0

    async def async_will_remove_from_hass(self) -> None:
        """实体从 HA 移除前的清理钩子.

        HA 在卸载集成或重启时调用，确保：
          1. 取消应用列表轮询与重连两个后台 Task，停止后台行为。
          2. 主动断开 MQTT 连接，向电视侧发送 DISCONNECT。

        注意：这里不能删除仪表盘里的遥控器 section。HA 重启、集成重载、
        实体重载都会走到本钩子，而卡片的创建只发生在绑定流程中，删除后不会
        自动补回来，重启一次仪表盘就变成空白页。真正的清理放在
        __init__.async_remove_entry（配置项被删除时才执行）。
        """
        self._cancel_apps_poll_task()
        self._cancel_reconnect_task()
        await self._mqtt_client.disconnect()

    @property
    def is_on(self) -> bool:
        """遥控器"开关"状态，映射为 MQTT 连接状态.

        HA RemoteEntity 使用 is_on 表示设备是否处于可控状态。
        此处以 MQTT 连接是否建立作为判断标准：
          - True：已连接，可以发送指令。
          - False：未连接，指令无法送达。
        """
        return self._attr_available

    @property
    def extra_state_attributes(self) -> dict:
        """额外属性：电视端加密 deviceId.

        新指令集的 topic 都不含 device_id，该值只由 getdeviceinfo 握手获得，
        用于排障与确认连接的是哪台电视，因此拿不到时直接省略该属性。
        """
        attrs: dict = {}
        tv_device_id = self._mqtt_client.tv_device_id
        if tv_device_id:
            attrs["tv_device_id"] = tv_device_id
        return attrs

    @property
    def device_info(self) -> dict:
        """返回设备信息，用于 HA 设备注册表.

        HA 通过 identifiers 将多个实体归属到同一个设备，
        前端"设备页"会展示此处配置的制造商、型号等信息。
        """
        return {
            # 以 (domain, device_id) 作为全局唯一设备标识
            "identifiers": {(DOMAIN, self._device_id)},
            "name": self._attr_name,
            "manufacturer": "TV Control",
            "model": "Smart TV",
        }

    async def async_turn_on(self, **kwargs) -> None:
        """开机——不支持（0.6.0 起移除 WOL 网络唤醒）.

        电视关机后 HomeLink 内嵌的 MQTT Broker 随之消失，任何 MQTT 指令
        都无法送达；集成不再提供远程开机能力。
        """
        raise HomeAssistantError(
            "本集成不支持远程开机：电视关机后与电视的连接不存在，"
            "请用电视遥控器或机身按键开机"
        )

    async def async_turn_off(self, **kwargs) -> None:
        """关机操作——发送电源键指令.

        通过发送 KEY_POWER 按键实现关机（或开关机切换，取决于电视当前状态）。
        """
        await self.async_send_command([KEY_POWER])

    async def async_toggle(self, **kwargs) -> None:
        """开关切换——发送电源键.

        注意：is_on 映射的是 MQTT 连接状态，不等于电视真实开关机；
        KEY_POWER 在电视侧本身就是开关切换语义，因此直接发一次即可。
        电视关机（Broker 不存在）时指令无法送达，本集成不提供远程开机能力。
        """
        await self.async_turn_off()

    async def async_learn_command(self, **kwargs) -> None:
        """学习按键——不支持，显式报错."""
        raise HomeAssistantError(
            "电视不支持学习按键：本集成直接向电视发送按键名，无需学习红外码。"
            "可用按键如 KEY_OK、KEY_POWER。"
        )

    async def async_delete_command(self, **kwargs) -> None:
        """删除已学习按键——不支持（没有可管理的按键库）."""
        raise HomeAssistantError(
            "电视不支持删除按键：本集成没有可管理的学习按键库。"
        )

    async def async_send_command(self, command, **kwargs) -> None:
        """向电视发送按键指令（HA Remote 平台标准接口）.

        协议说明：
          - payload 直接为按键名称字符串（如 "KEY_OK"），无需 JSON 包装。
          - 每次调用只处理 command 列表的第一个元素（单按键发送）。
            电视侧 MQTT 协议不支持批量按键，多余的指令会被丢弃并记录警告。

        Args:
            command: HA 框架传入的按键名称列表（如 ["KEY_OK"] 或 ["KEY_UP", "KEY_DOWN"]）。
            **kwargs: 框架预留参数（如 num_repeats、delay_secs），当前不使用。
        """
        cmd = command[0]
        if len(command) > 1:
            # 电视侧不支持批量指令，多余的按键名丢弃并记录警告，便于排查配置错误
            _LOGGER.warning(
                "Only single command supported, ignoring extra: %s", command[1:]
            )
        _LOGGER.info("Remote sending command %s to %s", cmd, self._command_topic)
        await self._mqtt_client.publish(self._command_topic, cmd)
