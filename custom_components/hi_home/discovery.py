"""设备发现模块：mDNS(Bonjour) 扫描、HomeLink 端口探测、设备身份解析.

单一事实源：所有"找到电视"的能力集中在这里，供两个调用方共用——
  1. config_flow.py：绑定阶段主动扫描，产出候选设备列表供用户选择；
  2. remote.py：断连重连阶段按 deviceid 重新定位电视当前 IP。

协议口径依据《模块设计-苹果家庭助手-V2.0》4.2.8「发现设备流程」：
  - 电视端在 MqttBrokerService 就绪后广播 DNS-SD 记录，服务类型
    `_hitv-homelink-mqtt._tcp.local.`，SRV 端口即 Broker 真实监听端口；
  - TXT 字段：id=deviceId、md=Build.MODEL、port=端口、ver=payload 版本、
    tv_name=电视名称；sh/pver/txts 由电视侧维护，HA 侧不需要；
  - 身份只认 TXT `id`（deviceId），缺失或为空必须整台丢弃，
    不能拿实例名之类的东西顶替，否则会生成一批"幽灵设备"；
  - 广播在主进程、HomeKit 在 homelink 进程，服务类型与端口都隔离
    （`_hitv-homelink-mqtt` 37771 vs `_hap` 11969），互不影响。

设计约束：
  - 全部为无状态函数，不持有 ConfigFlow 会话状态，也不依赖 HA 实体；
  - 不缓存扫描结果：mDNS 回答的是"此刻谁可达"，缓存会让重连连回旧 IP；
  - IP 一律取服务记录解析出的 A 记录，不信任 hostname（电视端用
    JmDNS.create(本机 IP) 建实例，hostname 可能是 localhost 之类的通用名）。
"""
from __future__ import annotations

import asyncio
import logging
from ipaddress import IPv4Address
from typing import Any

from homeassistant.components.zeroconf import async_get_async_instance
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo

from .const import CONF_HOST, MQTT_PORT

_LOGGER = logging.getLogger(__name__)

# 电视端 CONST 里的服务类型。文档 4.2.8.2 表格写作
# "_hitv-homeLink-mqtt._tcp.local."（5.5.2 代码片段写成 _hvit-... 系笔误），
# 但 2026-12 实测（VIDAA_TV 投影端广播）实际类型为全小写：
#   _hitv-homelink-mqtt._tcp.local.
# python-zeroconf 的 ServiceBrowser 对类型大小写敏感（camelCase 版本 0 命中），
# 因此这里必须与广播逐字符一致；改动时必须同步 manifest.json 的 zeroconf 声明。
MDNS_SERVICE_TYPE = "_hitv-homelink-mqtt._tcp.local."

# TXT 字段名（电视端 buildTxtRecords() 的 key，大小写敏感）
TXT_DEVICE_ID = "id"
TXT_MODEL = "md"
TXT_PORT = "port"
TXT_VERSION = "ver"
TXT_TV_NAME = "tv_name"

# 收包窗口：绑定阶段要收全（电视应答可能较慢），重连阶段要快（不能拖慢恢复）
MDNS_TIMEOUT = 5.0
MDNS_TIMEOUT_RECONNECT = 3.0

# 单条服务记录补全 SRV/TXT/A 的超时（毫秒）
MDNS_INFO_TIMEOUT = 3000

# 单次外部 I/O 超时（秒）
PORT_PROBE_TIMEOUT = 5.0

# 候选设备的数据形状：
#   {CONF_HOST: str, CONF_NAME: str, "id": str, "port": int, "model": str}
# id 只来自 TXT "id"，取不到该字段的设备不会出现在候选里。
Device = dict[str, Any]


def decode_properties(properties: Any) -> dict[str, str]:
    """把 zeroconf 的 TXT 记录（bytes 键值）解码成 str 字典."""
    decoded: dict[str, str] = {}
    if not properties:
        return decoded
    for key, value in dict(properties).items():
        if isinstance(key, bytes):
            key = key.decode("utf-8", "replace")
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        elif value is None:
            value = ""
        decoded[str(key)] = str(value).strip()
    return decoded


def parse_device_id(properties: Any) -> str | None:
    """从 TXT 取电视 deviceid（HA 侧 unique_id 的唯一来源）.

    文档要求"获取不到该字段或同时为空，需要过滤掉"，所以这里不做任何
    兜底（不退回实例名、不退回 IP），拿不到就返回 None 让调用方丢弃。
    """
    device_id = decode_properties(properties).get(TXT_DEVICE_ID, "").strip()
    return device_id or None


def parse_txt_port(properties: Any, fallback: int = MQTT_PORT) -> int:
    """从 TXT 取 MQTT 端口（电视端支持动态端口，37771 只是保底值）."""
    raw = decode_properties(properties).get(TXT_PORT, "")
    try:
        port = int(raw)
    except (TypeError, ValueError):
        return fallback
    if 0 < port < 65536:
        return port
    return fallback


def parse_service_name(name: str) -> str:
    """服务实例名 "Hisense TV-3f9a2c._hitv-homelink-mqtt._tcp.local." → 实例名."""
    label = str(name).split(".", 1)[0].strip()
    return label or str(name)


def pick_ipv4(addresses: Any) -> str | None:
    """从地址集合里挑一个 IPv4；取不到返回 None.

    优先 IPv4：本集成的 HomeLink 连接全是 IPv4 局域网地址，
    而 mDNS 同一服务可能同时给出 IPv6 link-local，交给下层反而连不上。
    """
    if not addresses:
        return None
    try:
        candidates = list(addresses)
    except TypeError:
        candidates = [addresses]
    for address in candidates:
        try:
            return str(IPv4Address(str(address)))
        except ValueError:
            continue
    return None


def build_device(
    host: str,
    instance_name: str,
    properties: Any,
    srv_port: int | None = None,
) -> Device | None:
    """按文档口径组装一台候选电视；缺少 deviceid 时返回 None.

    Args:
        host: SRV 解析出的 IPv4。
        instance_name: 服务实例名（已是清洗后的 <产品名>-<deviceId 前 6 位>）。
        properties: TXT 记录。
        srv_port: SRV 记录里的端口，作为 TXT port 缺失时的中间回退。
    """
    device_id = parse_device_id(properties)
    if not device_id:
        _LOGGER.debug("[mDNS扫描] %s 缺少 TXT id，按文档要求丢弃", instance_name)
        return None

    txt = decode_properties(properties)
    # 展示名优先 TXT tv_name（用户自己设的电视名），没有才用实例名
    name = txt.get(TXT_TV_NAME) or instance_name
    port = parse_txt_port(properties, srv_port or MQTT_PORT)
    return {
        CONF_HOST: host,
        CONF_NAME: name,
        "id": device_id,
        "port": port,
        "model": txt.get(TXT_MODEL, ""),
        "instance": instance_name,
    }


def device_from_zeroconf(discovery_info: Any) -> Device | None:
    """把 HA 的 ZeroconfServiceInfo 归一化成候选设备.

    config_flow 的被动发现与主动扫描共用这份解析，避免两处出现
    "同一台电视两种身份"的漂移。
    """
    addresses = getattr(discovery_info, "ip_addresses", None) or []
    host = pick_ipv4(addresses)
    if host is None:
        host = pick_ipv4(getattr(discovery_info, "ip_address", None))
    if host is None:
        return None

    instance_name = parse_service_name(getattr(discovery_info, "name", "") or "")
    if not instance_name:
        instance_name = str(getattr(discovery_info, "hostname", "") or host)

    try:
        srv_port = int(getattr(discovery_info, "port", 0) or 0) or None
    except (TypeError, ValueError):
        srv_port = None

    return build_device(
        host, instance_name, getattr(discovery_info, "properties", None), srv_port
    )


async def async_probe_port(
    host: str, port: int = MQTT_PORT, timeout: float = PORT_PROBE_TIMEOUT
) -> bool:
    """测试 host:port 的 TCP 连通性.

    发现阶段用它确认 Broker 真的在监听：文档明确"先启动 Broker 再广播"，
    但仍要防住"广播了却没起来"的窗口期；绑定完成后连接也走同一端口。
    """
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout
        )
        writer.close()
        await writer.wait_closed()
        return True
    except (OSError, asyncio.TimeoutError):
        return False


def _device_port(device: Device) -> int:
    """取候选设备的连接端口（TXT port > SRV port > 37771 保底）."""
    try:
        port = int(device.get("port") or MQTT_PORT)
    except (TypeError, ValueError):
        return MQTT_PORT
    return port if 0 < port < 65536 else MQTT_PORT


async def _async_resolve_service(
    zeroconf_instance: Any, name: str
) -> AsyncServiceInfo | None:
    """补全单条服务记录（SRV/TXT/A/AAAA），失败返回 None."""
    info = AsyncServiceInfo(MDNS_SERVICE_TYPE, name)
    try:
        resolved = await info.async_request(
            zeroconf_instance, MDNS_INFO_TIMEOUT
        )
    except Exception as exc:  # noqa: BLE001
        # 单条记录补全失败只影响这一台设备，不应让整轮扫描失败
        _LOGGER.debug("[mDNS扫描] 解析服务 %s 失败: %s", name, exc)
        return None
    if not resolved:
        _LOGGER.debug("[mDNS扫描] 服务 %s 在超时内未回包", name)
        return None
    return info


async def async_scan_mdns(
    hass: HomeAssistant,
    *,
    timeout: float = MDNS_TIMEOUT,
    log_prefix: str = "[mDNS扫描]",
) -> tuple[list[Device], bool]:
    """主动浏览 HomeLink 的 mDNS 服务并收集电视候选.

    Args:
        timeout: 收包窗口秒数。绑定场景用 MDNS_TIMEOUT，重连场景用
            MDNS_TIMEOUT_RECONNECT。
        log_prefix: 日志前缀，用于区分"绑定扫描"与"重连扫描"两条调用路径。

    Returns:
        (devices, scan_failed)。scan_failed=True 表示 mDNS 浏览本身失败
        （例如共享 zeroconf 实例不可用），此时 devices 为空，调用方应据此
        给出"网络层故障"而非"没找到电视"的提示。
    """
    found_names: set[str] = set()

    def _on_service(zeroconf, service_type, name, state_change) -> None:
        """浏览回调：只收新增事件，Removed/Updated 不重复入列.

        注意参数名必须与 zeroconf 的关键字调用一致，改名会 TypeError。
        """
        if state_change is ServiceStateChange.Added:
            found_names.add(name)

    try:
        async_zeroconf = await async_get_async_instance(hass)
        # 复用 HA 的共享 zeroconf 实例：自建实例会和 HA 抢 5353 端口，
        # 且容器里多开 socket 更容易触发防火墙策略。
        zeroconf_instance = async_zeroconf.zeroconf
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("%s 获取 zeroconf 实例失败: %s", log_prefix, err)
        return [], True

    browser = AsyncServiceBrowser(
        zeroconf_instance, MDNS_SERVICE_TYPE, handlers=[_on_service]
    )
    try:
        _LOGGER.info("%s 浏览 %s，收包窗口 %ss", log_prefix, MDNS_SERVICE_TYPE, timeout)
        await asyncio.sleep(timeout)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("%s mDNS 浏览失败: %s", log_prefix, err)
        return [], True
    finally:
        try:
            await browser.async_cancel()
        except Exception:  # noqa: BLE001
            pass

    devices: dict[str, Device] = {}
    for name in sorted(found_names):
        info = await _async_resolve_service(zeroconf_instance, name)
        if info is None:
            continue
        host = pick_ipv4(info.parsed_addresses())
        if host is None:
            _LOGGER.debug("%s 服务 %s 没有可用的 IPv4 地址", log_prefix, name)
            continue
        device = build_device(
            host,
            parse_service_name(name),
            info.properties,
            getattr(info, "port", None),
        )
        if device is None:
            continue
        _LOGGER.info(
            "%s 应答 host=%s name=%s id=%s port=%s model=%s",
            log_prefix,
            host,
            device[CONF_NAME],
            device["id"],
            device["port"],
            device.get("model") or "unknown",
        )
        # 以 host 去重：同一台电视可能同时以多个实例名广播
        devices[host] = device

    result = list(devices.values())
    _LOGGER.info("%s 收到 %s 台候选设备", log_prefix, len(result))
    return result, False


async def async_filter_homelink(
    devices: list[Device],
    *,
    port: int | None = None,
    timeout: float = PORT_PROBE_TIMEOUT,
    log_prefix: str = "[mDNS扫描]",
) -> list[Device]:
    """只保留 HomeLink MQTT 端口真的在监听的设备.

    端口按设备各自取（TXT port 支持动态端口）；显式传入 port 时以传入值为准，
    供"手动指定 37771 保底端口"这类场景复用。
    """
    if not devices:
        return []
    targets = [
        port if port is not None else _device_port(device) for device in devices
    ]
    reachable = await asyncio.gather(
        *(
            async_probe_port(device[CONF_HOST], target, timeout=timeout)
            for device, target in zip(devices, targets)
        )
    )
    for device, target, is_reachable in zip(devices, targets, reachable):
        _LOGGER.info(
            "%s 设备 host=%s name=%s 端口 %s %s",
            log_prefix,
            device[CONF_HOST],
            device[CONF_NAME],
            target,
            "可达" if is_reachable else "不可达",
        )
    matches = [
        device for device, is_reachable in zip(devices, reachable) if is_reachable
    ]
    _LOGGER.info(
        "%s 候选 %s 台，其中 %s 台 HomeLink 端口可达",
        log_prefix,
        len(devices),
        len(matches),
    )
    return matches


async def async_find_homelink_host(
    hass: HomeAssistant,
    expected_identity: str | None,
    *,
    timeout: float = MDNS_TIMEOUT_RECONNECT,
    log_prefix: str = "[重连扫描]",
) -> str | None:
    """按 deviceid 匹配电视当前 IP（供断连重连使用）.

    顺序刻意是"先探测端口、再比对身份"：候选里可能混着已关机但记录还没
    超时失效的设备，对不可达的设备做身份比对没有意义。

    身份口径与配置项 unique_id 一致，都是 TXT `id`（deviceId）。
    """
    devices, scan_failed = await async_scan_mdns(
        hass, timeout=timeout, log_prefix=log_prefix
    )
    if scan_failed or not devices:
        return None

    reachable = await async_filter_homelink(devices, log_prefix=log_prefix)
    if not reachable:
        return None

    if not expected_identity:
        host = reachable[0][CONF_HOST]
        _LOGGER.info("%s 条目缺少身份标识，返回首个可达电视: %s", log_prefix, host)
        return host

    expected = str(expected_identity).strip().lower()
    for device in reachable:
        _LOGGER.info(
            "%s host=%s id=%s expected=%s",
            log_prefix,
            device[CONF_HOST],
            device.get("id") or "unknown",
            expected_identity,
        )
        if str(device.get("id", "")).strip().lower() == expected:
            return device[CONF_HOST]
    return None
