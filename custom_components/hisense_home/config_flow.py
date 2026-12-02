"""Config flow for TV Control integration."""
import hashlib
import logging
import uuid
from typing import Any
from urllib.parse import urlparse

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import CONF_NAME

from .const import (
    CONF_ADD_TO_DASHBOARD,
    CONF_DASHBOARD_ID,
    CONF_DEVICE_ID,
    CONF_HOST,
    CONF_MQTT_PASSWORD,
    CONF_MQTT_USERNAME,
    CONF_NEW_VIEW_PATH,
    CONF_NEW_VIEW_TITLE,
    CONF_PIN,
    CONF_VIEW_PATH,
    DEFAULT_AUTO_ADD_DASHBOARD,
    DOMAIN,
    MQTT_CREDENTIAL_PWD_SALT,
    MQTT_CREDENTIAL_USER_SALT,
    MQTT_CREDENTIAL_USERNAME_PREFIX,
    MQTT_PORT,
)
from .dashboard import (
    DASHBOARD_NEW_ID,
    DASHBOARD_NEW_VIEW_PATH,
    DASHBOARD_NEW_VIEW_TITLE,
    async_get_dashboard_choices,
    build_dashboard_title,
)
from .discovery import (
    async_fetch_device_info,
    async_filter_homelink,
    async_probe_port,
    async_ssdp_scan,
    parse_mac_identity,
)
from .mqtt import async_test_connection

_LOGGER = logging.getLogger(__name__)


def generate_mqtt_credentials(pin: str) -> tuple[str, str]:
    """根据 PIN 码生成 MQTT 连接的用户名和密码.

    算法规则与电视端 HomeLink 保持一致：
    - username = "homelink_" + SHA256(PIN + "homelink_user_salt").hex()[:8]
    - password = SHA256(PIN + "homelink_pwd_salt").hex()[:16]
    """
    username = MQTT_CREDENTIAL_USERNAME_PREFIX + hashlib.sha256(
        (pin + MQTT_CREDENTIAL_USER_SALT).encode()
    ).hexdigest()[:8]
    password = hashlib.sha256(
        (pin + MQTT_CREDENTIAL_PWD_SALT).encode()
    ).hexdigest()[:16]
    return username, password


class TVControlConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for TV Control."""

    VERSION = 4

    def __init__(self) -> None:
        """初始化配置流程状态。"""
        self._host: str | None = None
        self._name: str | None = None
        self._device_id: str | None = None
        self._pin: str | None = None
        self._mqtt_username: str | None = None
        self._mqtt_password: str | None = None
        self._dashboard_id: str | None = None
        self._view_path: str | None = None
        self._new_view_title: str | None = None
        self._new_view_path: str | None = None
        self._discovered_devices: dict[str, dict[str, str]] = {}

    async def async_step_user(self, user_input=None):
        """主动发送 SSDP M-SEARCH，并展示扫描后的可用电视。"""
        # 发现能力统一由 discovery.py 提供，与 remote 的重连扫描共用同一实现
        devices, scan_error = await async_ssdp_scan(self.hass)
        if scan_error:
            return self.async_abort(reason="scan_failed")
        if not devices:
            return self.async_abort(reason="no_ssdp_response")

        available_devices = await async_filter_homelink(devices)
        if not available_devices:
            # SSDP 扫描到了电视但无法连接 HomeLink MQTT 端口，给用户手动输入 IP 的入口。
            return await self.async_step_manual_ip()

        # 已绑定的电视不进下拉选项（彻底无法被选中），改为在表单描述中
        # 列出名称 + IP 并给出说明；下拉选项只保留未绑定的电视。
        configured_ids = self._configured_unique_ids()
        unbound_devices = [
            device for device in available_devices
            if device.get("id") not in configured_ids
        ]
        bound_devices = [
            device for device in available_devices
            if device.get("id") in configured_ids
        ]

        if not unbound_devices:
            # HA 的 abort 描述同样按 Markdown 渲染（breaks 模式），
            # 用列表逐台展示已绑定的电视（名称 + IP），而不是只给数量提示。
            bound_list = "\n".join(
                f"- {device[CONF_NAME]} ({device[CONF_HOST]})"
                for device in bound_devices
            )
            return self.async_abort(
                reason="all_devices_bound",
                description_placeholders={"bound_devices": bound_list},
            )

        self._discovered_devices = {
            device[CONF_HOST]: device for device in unbound_devices
        }

        # 表单描述按 Markdown 渲染，已绑定电视以列表形式逐台展示。
        bound_list = "\n".join(
            f"- {device[CONF_NAME]} ({device[CONF_HOST]})"
            for device in bound_devices
        ) or "无"
        return self._async_show_select_device_form(
            description_placeholders={"bound_devices": bound_list}
        )

    def _configured_unique_ids(self) -> set[str]:
        """收集当前已绑定电视的唯一标识集合."""
        return {entry.unique_id for entry in self._async_current_entries()}

    def _async_show_select_device_form(
        self,
        errors: dict | None = None,
        description_placeholders: dict | None = None,
    ):
        """展示电视选择表单；选项中仅包含未绑定的电视."""
        options: dict[str, str] = {
            host: f"{device[CONF_NAME]} ({host})"
            for host, device in self._discovered_devices.items()
        }
        return self.async_show_form(
            step_id="select_device",
            data_schema=vol.Schema({
                vol.Required("device"): vol.In(options),
            }),
            errors=errors or {},
            description_placeholders=description_placeholders,
        )

    async def async_step_select_device(self, user_input=None):
        """让用户从多个已发现且可连接的电视中选择一台。"""
        if user_input is None:
            return await self.async_step_user()
        device = self._discovered_devices[user_input["device"]]
        # 兜底：扫描后、提交前这段时间被其他流程绑定的情况。
        if device.get("id") in self._configured_unique_ids():
            return self._async_show_select_device_form({"base": "already_bound"})
        return await self._async_select_device(device)

    async def async_step_manual_ip(self, user_input=None):
        """SSDP 未发现可用电视时，允许用户手动输入 IP 地址绑定。"""
        errors = {}

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            if not await async_probe_port(host, MQTT_PORT):
                errors["base"] = "cannot_connect"
            else:
                self._host = host
                self._name = f"电视 {host}"
                # 手动输入时以 IP 作为临时唯一标识；PIN 验证后若未获取到 MAC 再用 uuid 兜底。
                self._device_id = host
                return await self.async_step_pin()

        return self.async_show_form(
            step_id="manual_ip",
            data_schema=vol.Schema({
                vol.Required(CONF_HOST): str,
            }),
            errors=errors,
        )

    async def async_step_ssdp(self, discovery_info: Any):
        """处理 HA 被动收到的兼容 DLNA/UPnP SSDP 广播。"""
        host = self._extract_discovery_host(discovery_info)
        location = self._extract_discovery_value(
            discovery_info, "ssdp_location", "_location_original", "location", "LOCATION"
        )
        if host is None:
            _LOGGER.debug("Ignoring SSDP discovery without a valid location: %s", discovery_info)
            return self.async_abort(reason="invalid_discovery")

        device_name = self._extract_discovery_name(discovery_info, host)
        device_id = self._extract_discovery_id(discovery_info, host)
        self._device_id = device_id

        # 尝试从设备描述 XML 获取真正的 friendlyName。
        if location:
            friendly_name, _mac_identity = await async_fetch_device_info(
                self.hass, location
            )
            if friendly_name:
                device_name = friendly_name

        _LOGGER.warning("[SSDP发现] discovery_info=%s", discovery_info)
        _LOGGER.warning(
            "[SSDP发现] name=%s, host=%s, id=%s, st=%s, server=%s, location=%s",
            device_name,
            host,
            device_id,
            self._extract_discovery_value(discovery_info, "st", "ST") or "unknown",
            self._extract_discovery_value(discovery_info, "server", "SERVER") or "unknown",
            location or "unknown",
        )

        # 同一电视可能针对多个 ST 分别广播，HA 会为每个匹配触发一次本方法；
        # 尽早以唯一 ID 去重，避免发现列表里出现重复卡片。
        await self.async_set_unique_id(device_id)

        # 若设备已配置但 IP 变化（网络切换 / DHCP 重新分配），以 SSDP 发现的地址为准，
        # 更新 host 后 HA 会自动重载该配置项，触发 remote 实体立即重新连接 MQTT，
        # 无需等待 60 秒重连周期。
        existing = next(
            (entry for entry in self._async_current_entries() if entry.unique_id == device_id),
            None,
        )
        if existing and existing.data.get(CONF_HOST) != host:
            _LOGGER.warning(
                "[SSDP发现] 已配置设备 IP 变化: %s -> %s, 立即更新并触发重连",
                existing.data.get(CONF_HOST),
                host,
            )

        self._abort_if_unique_id_configured(updates={CONF_HOST: host})

        self.context["title_placeholders"] = {"name": device_name}

        device = {
            CONF_HOST: host,
            CONF_NAME: device_name,
            "id": device_id,
        }
        if not await async_probe_port(host, MQTT_PORT):
            _LOGGER.debug("Ignoring DLNA device at %s because MQTT port is unavailable", host)
            return self.async_abort(reason="not_supported")
        return await self._async_select_device(device)

    async def _async_select_device(self, device: dict[str, str]):
        """保存发现到的设备，并进入 PIN 验证步骤。"""
        await self.async_set_unique_id(device["id"])
        # 若该设备已配置但 IP 变化，以最新发现地址为准更新 host，触发 HA 重载后立刻重连。
        self._abort_if_unique_id_configured(updates={CONF_HOST: device[CONF_HOST]})
        self._device_id = device["id"]
        self._host = device[CONF_HOST]
        self._name = device[CONF_NAME]
        _LOGGER.info("Discovered HomeLink TV via SSDP at %s (%s)", self._host, self._name)
        return await self.async_step_pin()

    @staticmethod
    def _extract_discovery_value(discovery_info: Any, *keys: str) -> str | None:
        """从不同 HA SSDP 数据版本中读取指定字段。"""
        sources = (
            discovery_info,
            getattr(discovery_info, "ssdp_headers", None),
            getattr(discovery_info, "upnp", None),
        )
        for source in sources:
            if source is None:
                continue
            for key in keys:
                value = source.get(key) if hasattr(source, "get") else None
                if value:
                    return str(value)
        return None

    @classmethod
    def _extract_discovery_host(cls, discovery_info: Any) -> str | None:
        """从 SSDP LOCATION URL 中提取发现电视的 IP 地址。"""
        location = cls._extract_discovery_value(
            discovery_info,
            "ssdp_location",
            "_location_original",
            "location",
            "LOCATION",
        )
        return urlparse(location).hostname if location else None

    @classmethod
    def _extract_discovery_id(cls, discovery_info: Any, host: str) -> str:
        """优先使用 MAC 身份，其次 UDN/USN，最后以发现地址兜底。

        电视跨网切换或恢复出厂后 UDN 可能变化，而 Wi-Fi/有线 MAC 相对稳定，
        因此优先从 modelDescription 提取 macWifi + macEthernet 组合作为唯一标识。
        """
        mac_identity = cls._extract_mac_identity(discovery_info)
        if mac_identity:
            return mac_identity
        raw_id = cls._extract_discovery_value(
            discovery_info, "UDN", "udn", "USN", "usn"
        ) or host
        return raw_id.split("::", 1)[0]

    @classmethod
    def _extract_mac_identity(cls, discovery_info: Any) -> str | None:
        """从 SSDP 发现信息中解析 modelDescription，提取 MAC 身份。"""
        model_description = cls._extract_discovery_value(
            discovery_info, "modelDescription", "model_description"
        )
        return parse_mac_identity(model_description)

    @classmethod
    def _extract_discovery_name(cls, discovery_info: Any, host: str) -> str:
        """获取 DLNA 设备名，无法获取时使用地址生成默认名称。"""
        return cls._extract_discovery_value(
            discovery_info,
            "friendlyName",
            "friendly_name",
            "modelName",
            "model_name",
            "server",
            "SERVER",
        ) or f"电视 {host}"

    async def async_step_pin(self, user_input=None):
        """Step 2 - 输入电视端 PIN 码，验证 MQTT 凭据."""
        errors = {}

        if user_input is not None:
            pin = user_input[CONF_PIN]

            # 根据 PIN 码生成 MQTT 认证信息
            mqtt_username, mqtt_password = generate_mqtt_credentials(pin)

            # 尝试用生成的凭据连接 MQTT Broker 验证 PIN 码是否正确
            # 试连与实体长连接共用 mqtt.py 的连接参数契约
            connected = await async_test_connection(
                self._host, mqtt_username, mqtt_password,
            )
            if not connected:
                errors["base"] = "invalid_pin"
            else:
                # PIN 验证通过，保存凭据。
                # device_id 使用 DLNA modelDescription 中的 MAC 身份（macWifi|macEthernet），
                # 比 uuid4 更稳定：即使电视 UDN 变化或跨网切换，仍能通过 MAC 识别同一设备。
                self._device_id = getattr(self, "_device_id", None) or uuid.uuid4().hex
                self._pin = pin
                self._mqtt_username = mqtt_username
                self._mqtt_password = mqtt_password

                # 代码级开关 DEFAULT_AUTO_ADD_DASHBOARD 控制是否自动进入仪表盘选择步骤。
                # 默认 False：直接完成绑定，UI 由用户自行搭建。
                # 改为 True 后，PIN 验证通过会弹出仪表盘选择页面并自动写入卡片。
                if DEFAULT_AUTO_ADD_DASHBOARD:
                    return await self.async_step_dashboard()
                return self._async_create_dashboard_entry(add_to_dashboard=False)

        data_schema = vol.Schema({
            vol.Required(CONF_PIN): str,
        })

        return self.async_show_form(
            step_id="pin",
            data_schema=data_schema,
            errors=errors,
        )

    async def async_step_dashboard(self, user_input=None):
        """选择遥控器卡片要放入的 Lovelace 仪表盘.

        与系统自带「添加到仪表盘」保持一致，只让用户选仪表盘，
        不选视图；后续沿用「复用第一个已有视图，没有则新建」的逻辑。

        下拉项分三类：新建独立仪表盘（默认，名称为「<DLNA 电视名称>遥控器 (<MAC
        后四位>)」、地址 /tv-remote-<MAC 后四位>/remote）、跳过（不写入任何卡片）、
        已有 storage 仪表盘列表。内置「概览」已由 HA 自带 strategy 仪表盘渲染，
        写不进卡片，故不列出。
        """
        errors = {}

        if user_input is not None:
            choice = user_input.get("dashboard_choice", "__skip__")
            if choice == "__skip__":
                return self._async_create_dashboard_entry(
                    add_to_dashboard=False
                )
            self._dashboard_id = choice
            return self._async_create_dashboard_entry(add_to_dashboard=True)

        choices = await async_get_dashboard_choices(self.hass)
        # 下拉项直接展示即将创建的仪表盘名称，避免用户以为还是固定的「电视遥控」
        new_dashboard_title = build_dashboard_title(self._name, self._device_id)
        options: dict[str, str] = {
            DASHBOARD_NEW_ID: f"新建独立仪表盘「{new_dashboard_title}」",
            "__skip__": "跳过，不添加到仪表盘",
        }
        for choice in choices:
            options[choice["dashboard_id"]] = choice["label"]

        # 默认选中「新建独立仪表盘」，避开往用户已有仪表盘里塞卡片导致的同名入口
        default_choice = DASHBOARD_NEW_ID

        return self.async_show_form(
            step_id="dashboard",
            data_schema=vol.Schema({
                vol.Required(
                    "dashboard_choice", default=default_choice
                ): vol.In(options),
            }),
            errors=errors,
        )

    def _async_create_dashboard_entry(self, add_to_dashboard: bool) -> dict:
        """根据用户选择创建最终配置条目."""
        # 「新建独立仪表盘」：写入时会先建盘，再按固定视图路径 remote 放卡片
        is_new_dashboard = self._dashboard_id == DASHBOARD_NEW_ID
        return self.async_create_entry(
            title=self._name,
            data={
                CONF_NAME: self._name,
                CONF_DEVICE_ID: self._device_id,
                CONF_HOST: self._host,
                CONF_PIN: self._pin,
                CONF_MQTT_USERNAME: self._mqtt_username,
                CONF_MQTT_PASSWORD: self._mqtt_password,
                CONF_ADD_TO_DASHBOARD: add_to_dashboard,
                CONF_DASHBOARD_ID: self._dashboard_id,
                CONF_VIEW_PATH: DASHBOARD_NEW_VIEW_PATH if is_new_dashboard else None,
                CONF_NEW_VIEW_TITLE: (
                    DASHBOARD_NEW_VIEW_TITLE if is_new_dashboard else None
                ),
                CONF_NEW_VIEW_PATH: (
                    DASHBOARD_NEW_VIEW_PATH if is_new_dashboard else None
                ),
            },
        )
