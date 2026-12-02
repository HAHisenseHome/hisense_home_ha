"""设备发现模块：SSDP 扫描、HomeLink 端口探测、DLNA 身份解析.

单一事实源：所有"找到电视"的能力集中在这里，供两个调用方共用——
  1. config_flow.py：绑定阶段主动扫描，产出候选设备列表供用户选择；
  2. remote.py：断连重连阶段按 MAC 身份重新定位电视当前 IP。

设计约束：
  - 全部为无状态函数，不持有 ConfigFlow 会话状态，也不依赖 HA 实体；
  - 不缓存扫描结果：SSDP 回答的是"此刻谁可达"，缓存会让重连连回旧 IP；
  - 身份口径唯一：优先 macWifi|macEthernet（DLNA modelDescription 解析），
    取不到时才依次回退 UDN/USN/host，两个调用方共享同一个回退顺序。

历史上这两处各写了一份扫描实现，靠注释约定同步，实际已经漂移
（超时 5s vs 3s、端口探测并发 vs 串行、XML 取 friendlyName vs 只取 MAC）。
本模块即为消除该重复而抽出，后续调整发现策略只改这里。
"""
from __future__ import annotations

import asyncio
import logging
import socket
import xml.etree.ElementTree as ET
from urllib.parse import urlparse

from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import aiohttp_client

from .const import CONF_HOST, MQTT_PORT

_LOGGER = logging.getLogger(__name__)

SSDP_MULTICAST_ADDRESS = "239.255.255.250"
SSDP_MULTICAST_PORT = 1900

# 只搜索 MediaRenderer:1：海信电视必然以该类型应答。
# ssdp:all / rootdevice / MediaServer 会让同一设备针对多个 ST 重复应答，
# 并带入大量无关设备（NAS、路由器、打印机），徒增探测开销。
SSDP_TARGETS = ("urn:schemas-upnp-org:device:MediaRenderer:1",)

# 收包窗口：绑定阶段要收全（电视应答可能较慢），重连阶段要快（不能拖慢恢复）。
SSDP_TIMEOUT = 5.0
SSDP_TIMEOUT_RECONNECT = 3.0

# 单次外部 I/O 超时（秒）
DEVICE_INFO_TIMEOUT = 5.0
PORT_PROBE_TIMEOUT = 5.0

_SOCKET_BUFFER = 65535

# 候选设备的数据形状（与 config_flow 既有结构保持一致，便于无痛替换）：
#   {CONF_HOST: str, CONF_NAME: str, "id": str, "location": str}
# id 的取值优先级：MAC 身份 > UDN/USN > host（见 _async_fill_details）。
Device = dict[str, str]


def parse_ssdp_response(payload: bytes) -> dict[str, str]:
    """解析 SSDP 的 HTTP 风格响应头；忽略 NOTIFY 与无效数据包.

    刻意只认 "HTTP/1.1 200" 开头：M-SEARCH 的应答是 200 OK，
    而 ssdp:alive 的 NOTIFY 是请求行形式，混进来会污染候选列表。
    """
    lines = payload.decode("utf-8", errors="replace").replace("\r", "").split("\n")
    if not lines or not lines[0].startswith("HTTP/1.1 200"):
        return {}
    return {
        key.strip().lower(): value.strip()
        for line in lines[1:]
        if ":" in line
        for key, value in [line.split(":", 1)]
    }


def parse_mac_identity(model_description: str | None) -> str | None:
    """从 modelDescription 的 key=value 块中提取 macWifi + macEthernet 身份.

    为什么不用 UDN：电视的 UDN 会随网络切换 / 恢复出厂变化，MAC 相对稳定。
    为什么拼两个网卡：modelDescription 里 mac / macWifi / macEthernet 不会同时为空，
    且 mac 可能与其中一个重复，取 wifi+有线 的组合能覆盖"换接入方式"的场景。
    """
    if not model_description:
        return None
    mac_wifi = ""
    mac_ethernet = ""
    for line in model_description.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().lower()
        value = value.strip().lower()
        if key == "macwifi":
            mac_wifi = value
        elif key == "macethernet":
            mac_ethernet = value
    identity = f"{mac_wifi}|{mac_ethernet}"
    return identity if identity != "|" else None


async def async_fetch_device_info(
    hass: HomeAssistant, location_url: str
) -> tuple[str | None, str | None]:
    """从 DLNA 设备描述 XML 中提取 (friendlyName, MAC 身份).

    LOCATION 指向的 description.xml 才是设备的权威自述：SSDP 应答头里的
    SERVER 只有型号串，friendlyName 和 MAC 都得从这里取。
    """
    try:
        session = aiohttp_client.async_get_clientsession(hass)
        async with asyncio.timeout(DEVICE_INFO_TIMEOUT):
            async with session.get(location_url) as resp:
                if resp.status != 200:
                    return None, None
                text = await resp.text()
    except Exception as exc:  # noqa: BLE001
        # 描述拉取失败只影响名称/身份精度，不应让整轮扫描失败
        _LOGGER.debug("获取设备描述失败 %s: %s", location_url, exc)
        return None, None

    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        _LOGGER.debug("解析设备描述失败 %s: %s", location_url, exc)
        return None, None

    friendly_name = None
    model_description = None
    for elem in root.iter():
        tag = elem.tag.split("}")[-1]  # 剥离命名空间
        if tag == "friendlyName" and elem.text and not friendly_name:
            friendly_name = elem.text.strip()
        elif tag == "modelDescription" and elem.text and not model_description:
            model_description = elem.text.strip()
            # modelDescription 一定排在 friendlyName 之后，拿到即可提前结束遍历
            break

    return friendly_name, parse_mac_identity(model_description)


async def async_probe_port(
    host: str, port: int, timeout: float = PORT_PROBE_TIMEOUT
) -> bool:
    """测试 host:port 的 TCP 连通性.

    37771 是本项目自定义的 HomeLink MQTT 端口，用它做"这台 DLNA 设备是不是
    海信电视"的指纹筛选——DLNA 本身没有固定服务端口。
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


async def _async_fill_details(hass: HomeAssistant, devices: list[Device]) -> None:
    """并发补全 friendlyName 与 MAC 身份（原地修改 devices）.

    并发而非串行：候选中常混着 NAS、路由器等无关 DLNA 设备，
    串行拉 XML 会让最坏耗时随设备数线性增长（每台 5s 超时）。
    """
    targets = [(index, device["location"]) for index, device in enumerate(devices) if device.get("location")]
    if not targets:
        return
    results = await asyncio.gather(
        *(async_fetch_device_info(hass, location) for _, location in targets)
    )
    for (index, _), (friendly_name, mac_identity) in zip(targets, results):
        if friendly_name:
            devices[index][CONF_NAME] = friendly_name
        if mac_identity:
            devices[index]["id"] = mac_identity


async def async_ssdp_scan(
    hass: HomeAssistant,
    *,
    timeout: float = SSDP_TIMEOUT,
    targets: tuple[str, ...] = SSDP_TARGETS,
    resolve_details: bool = True,
    log_prefix: str = "[SSDP扫描]",
) -> tuple[list[Device], bool]:
    """主动发送 M-SEARCH 并收集应答.

    Args:
        timeout: 收包窗口秒数。绑定场景用 SSDP_TIMEOUT，重连场景用
            SSDP_TIMEOUT_RECONNECT。
        resolve_details: 是否拉取设备描述 XML 补全 friendlyName/MAC。
            重连时可以先关掉，只对 TCP 可达的候选再补，省掉无关设备的请求。
        log_prefix: 日志前缀，用于区分"绑定扫描"与"重连扫描"两条调用路径。

    Returns:
        (devices, scan_failed)。scan_failed=True 表示 UDP 多播收发本身失败
        （例如容器 NAT 下拿不到多播回包），此时 devices 为空，调用方应据此
        给出"网络层故障"而非"没找到电视"的提示。
    """
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setblocking(False)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    # 以 host 去重：同一台电视可能对不同 ST 分别应答，同 host 只留最后一条
    responses: dict[str, Device] = {}

    try:
        sock.bind(("0.0.0.0", 0))
        _LOGGER.info("%s 发送 SSDP M-SEARCH 寻找电视", log_prefix)
        for target in targets:
            request = (
                "M-SEARCH * HTTP/1.1\r\n"
                f"HOST: {SSDP_MULTICAST_ADDRESS}:{SSDP_MULTICAST_PORT}\r\n"
                'MAN: "ssdp:discover"\r\n'
                "MX: 2\r\n"
                f"ST: {target}\r\n\r\n"
            ).encode()
            await loop.sock_sendto(
                sock, request, (SSDP_MULTICAST_ADDRESS, SSDP_MULTICAST_PORT)
            )

        deadline = loop.time() + timeout
        while (remaining := deadline - loop.time()) > 0:
            try:
                payload, address = await asyncio.wait_for(
                    loop.sock_recvfrom(sock, _SOCKET_BUFFER), timeout=remaining
                )
            except asyncio.TimeoutError:
                break
            headers = parse_ssdp_response(payload)
            if not headers:
                continue
            location = headers.get("location")
            host = urlparse(location).hostname if location else address[0]
            if host is None:
                continue
            # USN 形如 "uuid:xxx::urn:...::1"，取前半段作为回退身份
            device_id = (headers.get("usn") or location or host).split("::", 1)[0]
            _LOGGER.info(
                "%s 应答 host=%s st=%s server=%s usn=%s location=%s",
                log_prefix,
                host,
                headers.get("st", "unknown"),
                headers.get("server", "unknown"),
                headers.get("usn", "unknown"),
                location or "unknown",
            )
            # 完整响应头只在 DEBUG 输出：排查时临时开日志即可，避免日常刷屏
            _LOGGER.debug("%s 完整响应头 %s: %s", log_prefix, host, headers)
            responses[host] = {
                CONF_HOST: host,
                CONF_NAME: headers.get("server", f"DLNA 设备 {host}"),
                "id": device_id,
                "location": location or "",
            }
    except OSError as err:
        _LOGGER.warning("%s SSDP 收发失败: %s", log_prefix, err)
        return [], True
    finally:
        sock.close()

    devices = list(responses.values())
    if resolve_details:
        await _async_fill_details(hass, devices)

    _LOGGER.info("%s 收到 %s 台候选设备", log_prefix, len(devices))
    return devices, False


async def async_filter_homelink(
    devices: list[Device],
    *,
    port: int = MQTT_PORT,
    timeout: float = PORT_PROBE_TIMEOUT,
    log_prefix: str = "[SSDP扫描]",
) -> list[Device]:
    """只保留运行 HomeLink MQTT 服务的设备（并发探测业务端口）."""
    if not devices:
        return []
    reachable = await asyncio.gather(
        *(async_probe_port(device[CONF_HOST], port, timeout=timeout) for device in devices)
    )
    for device, is_reachable in zip(devices, reachable):
        _LOGGER.info(
            "%s 设备 host=%s name=%s HomeLink 端口 %s",
            log_prefix,
            device[CONF_HOST],
            device[CONF_NAME],
            "可达" if is_reachable else "不可达",
        )
    matches = [device for device, is_reachable in zip(devices, reachable) if is_reachable]
    _LOGGER.info(
        "%s 候选 %s 台，其中 %s 台暴露 HomeLink 端口 %s",
        log_prefix,
        len(devices),
        len(matches),
        port,
    )
    return matches


async def async_find_homelink_host(
    hass: HomeAssistant,
    expected_identity: str | None,
    *,
    timeout: float = SSDP_TIMEOUT_RECONNECT,
    port: int = MQTT_PORT,
    log_prefix: str = "[重连扫描]",
) -> str | None:
    """按身份匹配电视当前 IP（供断连重连使用）.

    顺序刻意是"先探测端口、再拉描述"：候选里混着无关 DLNA 设备，
    对不可达的设备拉 XML 纯属浪费；只有 37771 可达才值得解析 MAC。

    兼容旧条目：device_id 不含 "|" 说明是 uuid4/IP 时代的历史条目，
    无法按 MAC 精确匹配，降级为"首个可达电视"，保证老用户仍能恢复连接。
    """
    devices, scan_failed = await async_ssdp_scan(
        hass, timeout=timeout, resolve_details=False, log_prefix=log_prefix
    )
    if scan_failed or not devices:
        return None

    reachable = await async_filter_homelink(
        devices, port=port, log_prefix=log_prefix
    )
    if not reachable:
        return None

    if not (expected_identity and "|" in expected_identity):
        host = reachable[0][CONF_HOST]
        _LOGGER.info("%s 旧条目身份非 MAC 格式，返回首个可达电视: %s", log_prefix, host)
        return host

    await _async_fill_details(hass, reachable)
    for device in reachable:
        _LOGGER.info(
            "%s host=%s mac_identity=%s expected=%s",
            log_prefix,
            device[CONF_HOST],
            device.get("id"),
            expected_identity,
        )
        if device.get("id") == expected_identity:
            return device[CONF_HOST]
    return None
