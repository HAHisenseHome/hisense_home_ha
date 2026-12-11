"""TV Control - 通过 MQTT+TLS 直连电视内嵌 Broker 的集成（HomeLink 服务）."""
import hashlib
import logging
from pathlib import Path

import voluptuous as vol

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.typing import ConfigType

from .apps import AppListManager
from .dashboard import (
    async_delete_apps_dashboard_card,
    async_delete_remote_dashboard_card,
    async_ensure_remote_images,
    async_get_state_store,
)
from .const import (
    APP_LAUNCH_TYPE_AUTO,
    APP_LAUNCH_TYPE_PACKAGE,
    CONF_ADD_TO_DASHBOARD,
    CONF_APP_ID,
    CONF_DASHBOARD_ID,
    CONF_DEVICE_ID,
    CONF_HOST,
    CONF_LAUNCH_TYPE,
    CONF_MQTT_PASSWORD,
    CONF_MQTT_USERNAME,
    CONF_NEW_VIEW_PATH,
    CONF_NEW_VIEW_TITLE,
    CONF_PORT,
    CONF_VIEW_PATH,
    DOMAIN,
    KEY_MAP,
    MQTT_PORT,
    MQTT_TOPIC_COMMAND,
    SERVICE_LAUNCH_APP,
    SERVICE_REFRESH_APPS,
    SERVICE_SEND_COMMAND,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["remote", "media_player"]

# 本集成只通过配置条目（config entry）添加，不支持 YAML 配置；
# hassfest 要求实现了 async_setup 的集成声明 CONFIG_SCHEMA。
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# 服务参数校验：放在 Python 注册侧才会真正生效（services.yaml 仅是 UI 元数据）
SCHEMA_SEND_COMMAND = vol.Schema(
    {
        vol.Required(CONF_DEVICE_ID): cv.string,
        vol.Required("command"): cv.string,
    }
)
SCHEMA_LAUNCH_APP = vol.Schema(
    {
        vol.Required(CONF_DEVICE_ID): cv.string,
        vol.Required(CONF_APP_ID): cv.string,
        vol.Optional(CONF_LAUNCH_TYPE, default=APP_LAUNCH_TYPE_AUTO): vol.In(
            [APP_LAUNCH_TYPE_AUTO, APP_LAUNCH_TYPE_PACKAGE]
        ),
    }
)
SCHEMA_REFRESH_APPS = vol.Schema({vol.Required(CONF_DEVICE_ID): cv.string})


def _find_entry_data(hass: HomeAssistant, target: str) -> dict | None:
    """按 device_id 或实体 entity_id 查找配置项运行时数据.

    target 三种格式都接受:
      · device_id 精确匹配（后端 MQTT topic 拼接用）
      · remote 实体 entity_id（data["entity"]，传输控按键）
      · media_player 实体 entity_id（data["media_player_entity_id"]，
        启动应用/刷新列表最常用的写法）

    注意：一个配置项会创建两个实体（remote + media_player），
    两个都要能命中，否则用户从状态页复制哪个都可能落空。
    """
    for data in hass.data.get(DOMAIN, {}).values():
        if isinstance(data, dict) and data.get(CONF_DEVICE_ID) == target:
            return data

    for data in hass.data.get(DOMAIN, {}).values():
        if not isinstance(data, dict):
            continue
        # remote 实体（遥控器）
        entity = data.get("entity")
        if entity is not None and entity.entity_id == target:
            return data
        # media_player 实体（应用列表/启动应用）
        if data.get("media_player_entity_id") == target:
            return data
    return None


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the TV Control component."""
    hass.data.setdefault(DOMAIN, {})

    # HA 完全启动后再注册前端资源；此时 Lovelace 已初始化，
    # 比在 async_setup 早期直接注册更可靠。
    async def _setup_frontend(_event=None):
        await _async_register_frontend(hass)

    if hass.state == CoreState.running:
        await _setup_frontend()
    else:
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _setup_frontend)

    return True


async def _async_register_frontend(hass: HomeAssistant) -> None:
    """注册集成自带的前端 JS 资源，让 Lovelace 能加载 custom:hisense_home-remote 卡片.

    HA 2026 推荐通过 Lovelace resources 注册 JS 模块（res_type=module），
    同时保留 add_extra_js_url 作为兜底；manifest.json 需要声明 frontend/http 依赖。
    """
    if hass.data.get(DOMAIN, {}).get("_frontend_registered"):
        return

    frontend_dir = Path(__file__).resolve().parent / "frontend"
    if not frontend_dir.is_dir():
        _LOGGER.warning("[Frontend] 前端资源目录不存在: %s", frontend_dir)
        return

    # 用文件内容哈希做版本号，避免浏览器缓存旧的 hisense_home.js，
    # 导致升级后页面仍是旧样式（表现为"改了没变化"）。
    js_path = frontend_dir / "hisense_home.js"
    try:
        version = await hass.async_add_executor_job(
            lambda: hashlib.sha256(js_path.read_bytes()).hexdigest()[:10]
        )
    except OSError:
        version = "0"
    _LOGGER.debug("[Frontend] hisense_home.js 版本 %s", version)

    url = f"/hisense_home_static/hisense_home.js?v={version}"

    try:
        await hass.http.async_register_static_paths(
            [StaticPathConfig("/hisense_home_static", str(frontend_dir), False)]
        )
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning("[Frontend] 注册静态路径失败: %s", exc)
        return

    # 兜底：旧版 add_extra_js_url，在 HA 2026 中部分场景仍需要
    try:
        add_extra_js_url(hass, url)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("[Frontend] add_extra_js_url 失败: %s", exc)

    async def _ensure_resource(_now=None):
        """等待 Lovelace resources 加载完成后再注册/更新 JS 模块."""
        try:
            lovelace = hass.data.get("lovelace")
            if lovelace is None:
                async_call_later(hass, 5, _ensure_resource)
                return

            # HA 2026.5.1+ 中 hass.data["lovelace"] 是字典；旧版是 LovelaceData 对象。
            # 两种结构都要兼容，否则 resources 注册会被静默跳过。
            # LovelaceData 的属性叫 resource_mode（不是 mode），按属性名兼容两种结构。
            if isinstance(lovelace, dict):
                mode = lovelace.get("mode") or lovelace.get("resource_mode")
                resources = lovelace.get("resources")
            else:
                mode = getattr(lovelace, "resource_mode", None)
                resources = getattr(lovelace, "resources", None)

            if mode and mode != "storage":
                _LOGGER.info("[Frontend] Lovelace 为 YAML 模式，跳过 resources 注册")
                hass.data[DOMAIN]["_frontend_registered"] = True
                return

            if resources is None:
                hass.data[DOMAIN]["_frontend_registered"] = True
                return

            # DictStorageCollection 在首次访问时还没读盘，async_items() 会返回空列表，
            # 导致每次启动都判定“没有资源”而新建一条（重复条目就是这么堆出来的）。
            # async_get_info() 内部会 await _async_ensure_loaded，先调它把数据读进来。
            await resources.async_get_info()

            # 历史版本每次启动都会新增一条资源，导致 lovelace_resources 里堆出多条
            # 同域资源（旧 ?v= 的模块同样会被浏览器加载，旧 CSS/旧逻辑会跟新版打架，
            # 表现为“改了样式却没生效”）。这里收敛成只保留当前版本那一条：
            # 与目标 url 完全一致的复用它，其余的一律删掉，一条都没有才新建。
            existing = [
                r
                for r in resources.async_items()
                if r["url"].startswith("/hisense_home_static/")
            ]
            kept = False
            removed = 0
            for r in existing:
                if not kept and r["url"] == url:
                    kept = True
                    continue
                await resources.async_delete_item(r["id"])
                removed += 1
            if not kept:
                await resources.async_create_item(
                    {"res_type": "module", "url": url}
                )
            _LOGGER.info(
                "[Frontend] hisense_home.js 前端资源就绪，版本 %s（清理重复/过期 %s 条）",
                version,
                removed,
            )

            hass.data[DOMAIN]["_frontend_registered"] = True
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("[Frontend] 注册 Lovelace 资源失败: %s", exc)

    await _ensure_resource()


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up TV Control from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    # 注册集成自带的前端资源（自定义遥控器卡片），只需在首次加载时执行一次。
    await _async_register_frontend(hass)

    # 每次启动同步一次遥控器图片素材，确保集成升级后 /local 下的图片随之更新。
    if not hass.data[DOMAIN].get("_remote_images_ensured"):
        await async_ensure_remote_images(hass)
        hass.data[DOMAIN]["_remote_images_ensured"] = True

    device_id = entry.data[CONF_DEVICE_ID]
    host = entry.data[CONF_HOST]
    mqtt_username = entry.data[CONF_MQTT_USERNAME]
    mqtt_password = entry.data[CONF_MQTT_PASSWORD]
    port = entry.data.get(CONF_PORT, MQTT_PORT)  # mDNS TXT port，37771 为保底值
    # 新指令集：sendkey topic 固定，不再按 device_id 拼接
    command_topic = MQTT_TOPIC_COMMAND

    # app_manager：应用列表缓存与 getapps/launchapp 调度（remote 建连后注入发布通道）
    # 先把上次成功获取的应用列表从 .storage 恢复出来，电视离线或 MQTT 未连通时
    # 实体 source_list 与仪表盘应用宫格仍可展示最后一次数据，而不是空占位。
    app_manager = AppListManager(hass, device_id)
    await app_manager.async_load_cache()

    # 存储配置数据，供 remote 平台创建实体时使用
    hass.data[DOMAIN][entry.entry_id] = {
        CONF_DEVICE_ID: device_id,
        CONF_HOST: host,
        CONF_MQTT_USERNAME: mqtt_username,
        CONF_MQTT_PASSWORD: mqtt_password,
        "port": port,
        "command_topic": command_topic,
        "app_manager": app_manager,
    }

    # 注册发送指令的服务
    async def handle_send_command(call) -> None:
        """处理发送指令的服务调用.

        通过查找对应的实体来发送指令，统一出口。
        target 字段同时接受 device_id 和 entity_id 两种格式，
        具体匹配顺序见 _find_entry_data。
        """
        target = call.data[CONF_DEVICE_ID]
        command = call.data["command"]

        # 按键名归一：命中映射表的取表内值，目前只有历史别名 KEY_RETURNS 会被改成 KEY_BACK
        if command in KEY_MAP:
            payload = KEY_MAP[command]
            if payload != command:
                _LOGGER.info("Key mapped: %s -> %s", command, payload)
        else:
            # 不在映射表中的按键，原样发送并记录警告便于排查
            _LOGGER.warning("Unknown key '%s', sending as-is", command)
            payload = command

        entry_data = _find_entry_data(hass, target)
        if entry_data is None:
            # 抛异常而不是静默 return：前端“执行动作”会直接红字提示，
            # 避免用户以为指令发了而电视没反应
            raise HomeAssistantError(
                f"未找到电视 {target}（可填 device_id、remote.xxx 或 media_player.xxx）"
            )

        entity = entry_data.get("entity")
        if entity is None:
            raise HomeAssistantError(f"电视 {target} 的遥控实体尚未就绪")

        _LOGGER.info("Sending command to TV %s: %s", target, payload)
        await entity.async_send_command([payload])

    async def handle_launch_app(call) -> None:
        """处理启动应用的服务调用（app_id 支持应用名或包名，不支持深链）."""
        target = call.data[CONF_DEVICE_ID]
        app_id = call.data[CONF_APP_ID]
        launch_type = call.data.get(CONF_LAUNCH_TYPE, APP_LAUNCH_TYPE_AUTO)

        entry_data = _find_entry_data(hass, target)
        if entry_data is None:
            raise HomeAssistantError(
                f"未找到电视 {target}（可填 device_id、remote.xxx 或 media_player.xxx）"
            )

        manager = entry_data.get("app_manager")
        if manager is None:
            raise HomeAssistantError(f"电视 {target} 的应用管理器尚未就绪")

        _LOGGER.info("Launching app on TV %s: %s (%s)", target, app_id, launch_type)
        if not await manager.async_launch_app(app_id, launch_type):
            raise HomeAssistantError(
                f"启动应用失败：电视 {target} 的连接尚未就绪（请检查连接状态）"
            )

    async def handle_refresh_apps(call) -> None:
        """处理刷新应用列表的服务调用：重新发 getapps 并等待回推."""
        target = call.data[CONF_DEVICE_ID]

        entry_data = _find_entry_data(hass, target)
        if entry_data is None:
            raise HomeAssistantError(
                f"未找到电视 {target}（可填 device_id、remote.xxx 或 media_player.xxx）"
            )

        manager = entry_data.get("app_manager")
        if manager is None:
            raise HomeAssistantError(f"电视 {target} 的应用管理器尚未就绪")

        if not await manager.async_request_apps():
            _LOGGER.warning("TV %s did not report app list", target)

    if not hass.services.has_service(DOMAIN, SERVICE_SEND_COMMAND):
        hass.services.async_register(
            DOMAIN, SERVICE_SEND_COMMAND, handle_send_command, schema=SCHEMA_SEND_COMMAND
        )
    if not hass.services.has_service(DOMAIN, SERVICE_LAUNCH_APP):
        hass.services.async_register(
            DOMAIN, SERVICE_LAUNCH_APP, handle_launch_app, schema=SCHEMA_LAUNCH_APP
        )
    if not hass.services.has_service(DOMAIN, SERVICE_REFRESH_APPS):
        hass.services.async_register(
            DOMAIN, SERVICE_REFRESH_APPS, handle_refresh_apps, schema=SCHEMA_REFRESH_APPS
        )

    # 转发到平台，创建实体
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """配置项被真正删除时，清理本集成写入仪表盘的卡片.

    只能放在这里：async_will_remove_from_hass 在 HA 重启 / 集成重载 /
    实体重载时同样会被调用，若在那里删除卡片，而重建只发生在绑定流程中，
    重启一次仪表盘就会变成空白页。
    """
    ent_reg = er.async_get(hass)
    for entity in list(ent_reg.entities.values()):
        if entity.config_entry_id != entry.entry_id:
            continue
        try:
            if entity.entity_id.startswith("remote."):
                await async_delete_remote_dashboard_card(hass, entity.entity_id)
            elif entity.entity_id.startswith("media_player."):
                await async_delete_apps_dashboard_card(hass, entity.entity_id)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "[Dashboard] 删除配置项时清理 %s 的卡片失败: %s",
                entity.entity_id, exc,
            )

    # 顺手清掉持久化的落地记录，避免条目删了记录还在
    try:
        await async_get_state_store(hass).async_remove(entry.entry_id)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning("[Dashboard] 清理仪表盘落地记录失败: %s", exc)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """迁移旧版本配置项.

    版本 3 -> 4：增加仪表盘卡片相关字段，旧条目默认不再自动添加卡片，
    避免升级后突然修改用户仪表盘布局。
    版本 4 -> 5：条目增加 port（电视端 mDNS TXT 广播的 MQTT 端口），
    旧条目一律按 37771 保底值补齐。
    """
    if entry.version >= 5:
        return True

    data = {**entry.data}
    if entry.version < 4:
        data.setdefault(CONF_ADD_TO_DASHBOARD, False)
        data.setdefault(CONF_DASHBOARD_ID, None)
        data.setdefault(CONF_VIEW_PATH, None)
        data.setdefault(CONF_NEW_VIEW_TITLE, None)
        data.setdefault(CONF_NEW_VIEW_PATH, None)
    if entry.version < 5:
        data.setdefault(CONF_PORT, MQTT_PORT)

    hass.config_entries.async_update_entry(entry, data=data, version=5)
    _LOGGER.info("Migrated hisense_home config entry %s to version 5", entry.entry_id)
    return True
