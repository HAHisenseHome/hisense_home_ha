"""Config flow for TV Control integration."""
import hashlib
import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import CONF_NAME
from homeassistant.helpers import selector
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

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
    CONF_PORT,
    CONF_VIEW_PATH,
    DEFAULT_AUTO_ADD_DASHBOARD,
    DOMAIN,
    MQTT_CREDENTIAL_PWD_SALT,
    MQTT_CREDENTIAL_USER_SALT,
    MQTT_CREDENTIAL_USERNAME_PREFIX,
    MQTT_PORT,
    PENDING_DASHBOARD_DEVICES,
)
from .dashboard import (
    DASHBOARD_NEW_ID,
    DASHBOARD_NEW_VIEW_PATH,
    async_get_dashboard_choices,
    build_dashboard_title,
    build_dashboard_url_path,
)
from .discovery import (
    async_filter_homelink,
    async_probe_port,
    async_scan_mdns,
    device_from_zeroconf,
)
from .mqtt import async_verify_pin_and_fetch_device_id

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

    VERSION = 5

    def __init__(self) -> None:
        """初始化配置流程状态。"""
        self._host: str | None = None
        self._name: str | None = None
        self._device_id: str | None = None
        # 本次流程是否走「手动输入 IP」入口：该入口下 IP 只是临时标识，
        # 拿不到电视端 deviceId 时必须中止（见 async_step_pin）
        self._manual_ip: bool = False
        # 电视端 MQTT 端口：优先用 mDNS TXT port（支持动态端口），37771 保底
        self._port: int = MQTT_PORT
        self._pin: str | None = None
        self._mqtt_username: str | None = None
        self._mqtt_password: str | None = None
        self._dashboard_id: str | None = None
        self._view_path: str | None = None
        self._new_view_title: str | None = None
        self._new_view_path: str | None = None
        self._discovered_devices: dict[str, dict[str, str]] = {}
        # 手动 IP 步骤顶部展示的场景说明（已全部绑定时列出已绑定电视）
        self._manual_ip_context: str = ""

    async def async_step_user(self, user_input=None):
        """主动浏览 mDNS 服务，并展示扫描后的可用电视。"""
        # 发现能力统一由 discovery.py 提供，与 remote 的重连扫描共用同一实现
        devices, scan_error = await async_scan_mdns(self.hass)
        if scan_error:
            return self.async_abort(reason="scan_failed")
        if not devices:
            return self.async_abort(reason="no_mdns_response")

        available_devices = await async_filter_homelink(devices)
        if not available_devices:
            # mDNS 扫描到了设备但无法连接 HomeLink MQTT 端口，给用户手动输入 IP 的入口。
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
            # 自动发现的电视均已绑定：不再直接中止，而是转入手动 IP 表单，
            # 保留「添加其他电视」的入口（如未广播或未开机的电视）。
            bound_list = "\n".join(
                f"- {device[CONF_NAME]} ({device[CONF_HOST]})"
                for device in bound_devices
            )
            self._manual_ip_context = (
                f"自动发现的电视均已绑定，无需重复添加：\n{bound_list}\n\n"
            )
            return await self.async_step_manual_ip()

        self._discovered_devices = {
            device[CONF_HOST]: device for device in unbound_devices
        }

        # 表单描述按 Markdown 渲染，已绑定电视以列表形式逐台展示；
        # 无已绑定电视时整段不展示（避免出现「无」这种占位行）。
        if bound_devices:
            bound_list = "\n".join(
                f"- {device[CONF_NAME]} ({device[CONF_HOST]})"
                for device in bound_devices
            )
            bound_section = f"\n\n以下电视已绑定，不可重复添加：\n{bound_list}"
        else:
            bound_section = ""
        return self._async_show_select_device_form(
            description_placeholders={"bound_section": bound_section}
        )

    def _configured_unique_ids(self) -> set[str]:
        """收集当前已绑定电视的唯一标识集合."""
        return {entry.unique_id for entry in self._async_current_entries()}

    def _async_find_entry(self, device_id: str | None):
        """按 deviceId 找到已绑定的配置条目，没有则返回 None."""
        if not device_id:
            return None
        return next(
            (
                entry
                for entry in self._async_current_entries()
                if entry.unique_id == device_id
            ),
            None,
        )

    def _async_update_existing_entry(self, entry) -> dict:
        """电视已绑定：把本次验证通过的 IP/端口写回旧条目并结束流程.

        电视重新拿到的 IP 变了（DHCP 换址、切网），用户按旧习惯重新走一遍
        绑定流程时，不应产生第二条重复条目 —— 直接就地更新地址。HA 检测到
        条目数据变化后会重载该集成，遥控实体立即用新地址重连，无需等重连轮询。
        """
        old_host = entry.data.get(CONF_HOST)
        old_port = entry.data.get(CONF_PORT)
        changed = old_host != self._host or old_port != self._port

        if changed:
            self.hass.config_entries.async_update_entry(
                entry,
                data={**entry.data, CONF_HOST: self._host, CONF_PORT: self._port},
            )
            _LOGGER.warning(
                "[绑定] 电视 %s 已绑定，更新地址 %s:%s -> %s:%s 并触发重载",
                entry.title, old_host, old_port, self._host, self._port,
            )
        else:
            _LOGGER.info("[绑定] 电视 %s 已绑定且地址未变化: %s", entry.title, old_host)

        return self.async_abort(
            reason="device_updated" if changed else "device_already_bound",
            description_placeholders={
                "name": entry.title or self._name or "",
                "host": self._host or "",
            },
        )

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
            description_placeholders={
                "bound_section": "",
                **(description_placeholders or {}),
            },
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

    async def async_step_manual_ip(self, user_input=None, errors=None, default_host=None):
        """mDNS 未发现可用电视时，允许用户手动输入 IP 地址绑定.

        errors / default_host 供 PIN 步骤回退使用：手填 IP 绑定时若电视端不
        回 deviceId，会带着错误码和上次输入的 IP 回到本步骤，让用户改地址重试。
        """
        errors = dict(errors or {})

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            if not await async_probe_port(host, MQTT_PORT):
                errors["base"] = "cannot_connect"
            else:
                self._manual_ip = True
                self._host = host
                self._name = f"电视 {host}"
                # 手动输入时 IP 只是临时标识：PIN 验证后会再用 getdeviceinfo
                # 握手换成电视端持久 deviceId（拿不到则中止本流程，见 async_step_pin）。
                self._device_id = host
                self._port = MQTT_PORT
                return await self.async_step_pin()

        if "device_id_unavailable" in errors.values():
            # 从 PIN 步骤回退：能连上、PIN 也对，但对方不是（或不是同网段的）电视，
            # 这里不能再沿用「无法连接」的说明，否则提示与错误原因自相矛盾。
            context_section = (
                f"已连接到 {self._host}，但该地址未返回电视设备标识，"
                "通常表示它不在同一局域网，或 IP 填成了别的主机。\n\n"
            )
        else:
            context_section = self._manual_ip_context or (
                "已发现电视，但无法连接 HiHome 服务，"
                "请确认电视端已开启该服务。\n\n"
            )

        return self.async_show_form(
            step_id="manual_ip",
            data_schema=vol.Schema({
                vol.Required(CONF_HOST, default=default_host or ""): str,
            }),
            errors=errors,
            description_placeholders={"context_section": context_section},
        )

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo):
        """处理 HA 被动收到的 HomeLink mDNS 广播.

        服务类型 `_hitv-homelink-mqtt._tcp.local.` 是电视端为 HA 专门广播的，
        天然只包含海信电视；TXT 里的 `id` 就是 deviceId，直接用作 unique_id，
        `tv_name` 用作展示名，`port` 用作连接端口。
        """
        device = device_from_zeroconf(discovery_info)
        if device is None:
            # 地址不可解析或缺少 TXT id：文档要求这类记录直接过滤
            _LOGGER.debug(
                "Ignoring mDNS discovery without IPv4 or TXT id: %s",
                discovery_info,
            )
            return self.async_abort(reason="invalid_discovery")

        host = device[CONF_HOST]
        device_name = device[CONF_NAME]
        device_id = device["id"]
        device_port = device.get("port") or MQTT_PORT
        self._device_id = device_id
        self._port = device_port

        _LOGGER.warning(
            "[mDNS发现] name=%s, host=%s, id=%s, port=%s, model=%s, type=%s",
            device_name,
            host,
            device_id,
            device_port,
            device.get("model") or "unknown",
            getattr(discovery_info, "type", "unknown"),
        )

        # 同一台电视可能同时以多个实例名/接口广播（IPv4/IPv6、有线+无线、改名），
        # HA 会为每条匹配服务各触发一次本方法。这里必须用默认的
        # raise_on_progress=True 去重：若已有同 unique_id 的发现流程在等用户输入
        # PIN，新来的这条直接中止，「已发现」列表里只保留一张卡片。
        #
        # 反过来，用户主动从「添加条目」发起的流程走的是 _async_select_device，
        # 那里用 raise_on_progress=False，避免被这条停在 PIN 页的流程挡住。
        await self.async_set_unique_id(device_id)

        # 若设备已配置但 IP 变化（网络切换 / DHCP 重新分配），以 mDNS 发现的地址为准，
        # 更新 host 后 HA 会自动重载该配置项，触发 remote 实体立即重新连接 MQTT，
        # 无需等待重连周期。
        existing = next(
            (entry for entry in self._async_current_entries() if entry.unique_id == device_id),
            None,
        )
        if existing and existing.data.get(CONF_HOST) != host:
            _LOGGER.warning(
                "[mDNS发现] 已配置设备 IP 变化: %s -> %s, 立即更新并触发重连",
                existing.data.get(CONF_HOST),
                host,
            )

        self._abort_if_unique_id_configured(
            updates={CONF_HOST: host, CONF_PORT: device_port}
        )

        self.context["title_placeholders"] = {"name": device_name}

        if not await async_probe_port(host, device_port):
            _LOGGER.debug(
                "Ignoring HomeLink device at %s because port %s is unavailable",
                host,
                device_port,
            )
            return self.async_abort(reason="not_supported")
        return await self._async_select_device(device)

    async def _async_select_device(self, device: dict[str, Any]):
        """保存发现到的设备，并进入 PIN 验证步骤。"""
        # 与 async_step_zeroconf 同理：主动添加时不能因为「已发现」那条流程还停在
        # PIN 页而抛 already_in_progress，否则未绑定的电视永远添加不进去。
        await self.async_set_unique_id(device["id"], raise_on_progress=False)
        device_port = device.get("port") or MQTT_PORT
        # 若该设备已配置但 IP/端口变化，以最新发现结果为准更新，触发 HA 重载后立刻重连。
        self._abort_if_unique_id_configured(
            updates={CONF_HOST: device[CONF_HOST], CONF_PORT: device_port}
        )
        self._device_id = device["id"]
        self._host = device[CONF_HOST]
        self._name = device[CONF_NAME]
        self._port = device_port
        _LOGGER.info(
            "Discovered HomeLink TV via mDNS at %s:%s (%s)",
            self._host,
            self._port,
            self._name,
        )
        return await self.async_step_pin()

    async def async_step_pin(self, user_input=None):
        """Step 2 - 输入电视端 PIN 码，验证 MQTT 凭据."""
        errors = {}

        if user_input is not None:
            pin = user_input[CONF_PIN]

            # 根据 PIN 码生成 MQTT 认证信息
            mqtt_username, mqtt_password = generate_mqtt_credentials(pin)

            # 一条连接同时完成两件事：用 PIN 派生的凭据通过 Broker 认证（等价于
            # 校验 PIN 是否正确），再订阅上行子树发 getdeviceinfo 取电视端真实标识。
            # 不拆成「先试连、再握手」两步：两次串行 TLS 握手会让这个页面多等一倍。
            # 重试口径：认证失败立即报错不重试；拿到 deviceId 立即返回；
            # 只有「认证通过但没等到回包」才重连重试，最多 3 次。
            pin_ok, tv_device_id = await async_verify_pin_and_fetch_device_id(
                self._host, mqtt_username, mqtt_password, self._port,
            )
            if not pin_ok:
                errors["base"] = "invalid_pin"
            else:
                if tv_device_id:
                    if self._device_id and self._device_id != tv_device_id:
                        _LOGGER.warning(
                            "[绑定] 电视标识不一致: 发现阶段=%s, deviceinfo=%s,"
                            " 以电视端回包为准",
                            self._device_id, tv_device_id,
                        )
                    self._device_id = tv_device_id
                else:
                    # 手填 IP 时 IP 只是临时标识，拿它当 unique_id 会在电视换 IP
                    # 后变成一台新条目；而「TCP 能连上、PIN 也对、却不应答
                    # deviceinfo」通常意味着连到了别的主机或跨了网段，
                    # 因此这里不建条目，回到 IP 表单提示检查局域网。
                    if self._manual_ip:
                        _LOGGER.warning(
                            "[绑定] %s 认证通过但未回 getdeviceinfo，"
                            "手填 IP 路径中止，提示检查局域网",
                            self._host,
                        )
                        return await self.async_step_manual_ip(
                            errors={"base": "device_id_unavailable"},
                            default_host=self._host,
                        )
                    # mDNS 发现路径：TXT id 本身就是电视端广播的稳定标识，
                    # 回包缺失时沿用它继续绑定。
                    _LOGGER.warning(
                        "[绑定] %s 未响应 getdeviceinfo，沿用发现阶段标识 %s",
                        self._host, self._device_id,
                    )

                # 提交前再确认一次：期间可能已有另一条流程（发现或主动添加）
                # 把同一台电视绑完了；此时不再走仪表盘选择，而是把新 IP 写回旧条目。
                await self.async_set_unique_id(
                    self._device_id, raise_on_progress=False
                )
                existing = self._async_find_entry(self._device_id)
                if existing is not None:
                    return self._async_update_existing_entry(existing)

                # PIN 验证通过，保存凭据。
                # device_id 此时必定是电视端回包标识：mDNS 路径回包缺失可沿用
                # TXT id，手填 IP 路径回包缺失已在上面中止，不会走到这里。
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

        下拉项分三类：独立仪表盘（默认，名称为「电视名称 (MAC 后四位)」、
        地址 /tv-remote-<MAC 后四位>/remote）、跳过（不写入任何卡片）、
        已有 storage 仪表盘列表。内置「概览」已由 HA 自带 strategy 仪表盘渲染，
        写不进卡片，故不列出。

        同一台电视（deviceId 派生的 url_path 相同）之前建过的盘若还在，就把
        默认项就地显示成「使用已有仪表盘」并从列表里去掉重复项：否则会同时
        出现「新建独立仪表盘「TV15 (4637)」」和「TV15 (4637)」，看着像是
        要再建一个同名盘（实际写入时也是复用同一个 url_path）。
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

        # 这台电视之前建过的专属盘若还在，就复用而不是另建：
        # deviceId 派生的 url_path 稳定，能据此把已有盘认出来。
        expected_url_path = build_dashboard_url_path(self._device_id)
        existing_own = next(
            (c for c in choices if c.get("url_path") == expected_url_path), None
        )
        if existing_own is not None:
            own_action = "使用已有仪表盘"
            own_hint = "沿用这台电视已有的专属仪表盘"
            new_option_label = f"使用已有仪表盘「{new_dashboard_title}」"
            # 去掉重复项，避免同一台电视在列表里出现两次
            choices = [
                c
                for c in choices
                if c.get("dashboard_id") != existing_own["dashboard_id"]
            ]
        else:
            own_action = "新建独立仪表盘"
            own_hint = "为这台电视创建专属仪表盘"
            new_option_label = f"新建独立仪表盘「{new_dashboard_title}」"

        # 显式使用 LIST（单选圆钮）而不是 vol.In：vol.In 交给前端自动判断，
        # 选项变多（本例从 5 个增到 6 个）时前端会退化成下拉框，样式不固定。
        options = [
            selector.SelectOptionDict(
                value=DASHBOARD_NEW_ID,
                label=new_option_label,
            ),
            selector.SelectOptionDict(
                value="__skip__", label="跳过，不添加到仪表盘"
            ),
        ]
        options.extend(
            selector.SelectOptionDict(
                value=choice["dashboard_id"], label=choice["label"]
            )
            for choice in choices
        )

        # 默认选中独立仪表盘项：它是这台电视的专属盘，已存在时就是复用
        # （远程侧按固定 remote 视图写入，不会往其他盘里塞卡片）
        default_choice = DASHBOARD_NEW_ID

        return self.async_show_form(
            step_id="dashboard",
            data_schema=vol.Schema({
                vol.Required(
                    "dashboard_choice", default=default_choice
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=options,
                        mode=selector.SelectSelectorMode.LIST,
                    )
                ),
            }),
            errors=errors,
            description_placeholders={
                "own_action": own_action,
                "own_hint": own_hint,
            },
        )

    def _async_abort_stale_discovery_flows(self) -> None:
        """中止同一设备残留的 mDNS 发现流程.

        只处理同 handler、同 unique_id 且不是自己的流程：可能有多条（历史问题），
        也可能是来自另一个实例名/接口的同一次发现。
        """
        for flow in self.hass.config_entries.flow.async_progress_by_handler(DOMAIN):
            if flow["flow_id"] == self.flow_id:
                continue
            if flow["context"].get("unique_id") != self._device_id:
                continue
            _LOGGER.info(
                "[mDNS发现] 绑定完成，清理同设备残留的发现流程 %s",
                flow["flow_id"],
            )
            self.hass.config_entries.flow.async_abort(flow["flow_id"])

    def _async_create_dashboard_entry(self, add_to_dashboard: bool) -> dict:
        """根据用户选择创建最终配置条目."""
        # 绑定完成后清掉同一设备残留的发现流程（典型场景：发现卡片停在 PIN 页时
        # 用户改走「添加条目」），否则「已发现」里会继续显示这台已经绑好的电视。
        self._async_abort_stale_discovery_flows()
        if add_to_dashboard:
            # 刚绑定的首次加载要写卡：此时目标盘和视图可能都在、只是卡片不在
            # （典型场景是清理旧组件缓存时删了卡片），若不区分来源，探测逻辑会
            # 判成「用户主动删卡」并永久跳过。这里把设备号放进内存集合，由
            # remote 实体首次加载时消费一次；HA 重启后即失效，不影响原判定。
            self.hass.data.setdefault(DOMAIN, {}).setdefault(
                PENDING_DASHBOARD_DEVICES, set()
            ).add(self._device_id)
        # 「新建独立仪表盘」：写入时会先建盘，再按固定视图路径 remote 放卡片
        is_new_dashboard = self._dashboard_id == DASHBOARD_NEW_ID
        return self.async_create_entry(
            title=self._name,
            data={
                CONF_NAME: self._name,
                CONF_DEVICE_ID: self._device_id,
                CONF_HOST: self._host,
                CONF_PORT: self._port,
                CONF_PIN: self._pin,
                CONF_MQTT_USERNAME: self._mqtt_username,
                CONF_MQTT_PASSWORD: self._mqtt_password,
                CONF_ADD_TO_DASHBOARD: add_to_dashboard,
                CONF_DASHBOARD_ID: self._dashboard_id,
                CONF_VIEW_PATH: DASHBOARD_NEW_VIEW_PATH if is_new_dashboard else None,
                CONF_NEW_VIEW_TITLE: (
                    # 视图标题跟仪表盘标题一致（<电视名称> (<后四位>)），
                    # 否则侧边栏与页面内会显示两套名字。
                    build_dashboard_title(self._name, self._device_id)
                    if is_new_dashboard else None
                ),
                CONF_NEW_VIEW_PATH: (
                    DASHBOARD_NEW_VIEW_PATH if is_new_dashboard else None
                ),
            },
        )
