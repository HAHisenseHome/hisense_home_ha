"""仪表盘/视图的命名与 url_path 生成.

拆分自原 dashboard.py：这一层只处理「叫什么名字」，不碰 Lovelace 数据。
"""
import re

from .const import (
    DASHBOARD_NEW_URL_PATH,
    DASHBOARD_TITLE_SUFFIX,
    FALLBACK_DEVICE_NAME,
)

_IPV4_PATTERN = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")


def _strip_ip_from_name(name: str | None) -> str:
    """去掉名称里的 IPv4 地址.

    自动生成的名称形如「电视 192.168.50.132」，而 IP 会随 DHCP 重新分配，
    不适合作为长期标题；这里只保留 DLNA 名称部分。
    """
    if not name:
        return ""
    cleaned = _IPV4_PATTERN.sub("", name)
    # 名称里的空括号（如「客厅电视 ()」）一并去掉
    cleaned = re.sub(r"[（(]\s*[)）]", "", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned.strip(" -_·,，")


def display_device_name(device_name: str | None) -> str:
    """返回用于展示的电视名称（去掉 IP，空值时退回「电视」）."""
    return _strip_ip_from_name(device_name) or FALLBACK_DEVICE_NAME


def build_dashboard_title(
    device_name: str | None,
    device_id: str | None,
) -> str:
    """按「<DLNA 名称>遥控器 (<MAC 后四位>)」拼出仪表盘名称.

    同一家庭可能有多台同型号电视，DLNA 名称会完全一样，因此用网卡 MAC
    后四位做区分；IP 会变、且用户家里更习惯看短后缀。
    """
    title = f"{display_device_name(device_name)}{DASHBOARD_TITLE_SUFFIX}"
    suffix = mac_suffix(device_id)
    return f"{title} ({suffix})" if suffix else title


def _mac_hex(value: str | None) -> str | None:
    """把 aa:bb:cc:dd:ee:ff / aabbccddeeff 等写法规整为 12 位小写十六进制.

    全 0 / 全 F 是 DLNA 里的占位值，视为无效。
    """
    if not value:
        return None
    hex_only = re.sub(r"[^0-9a-fA-F]", "", value).lower()
    if len(hex_only) != 12 or hex_only in {"0" * 12, "f" * 12}:
        return None
    return hex_only


def mac_suffix(device_id: str | None) -> str:
    """取用于区分设备的短后缀（MAC 后四位，或 deviceId 后四位）.

    Args:
        device_id: 配置项 device_id。历史条目是 "macWifi|macEthernet"
            （有线优先取后四位）；新版条目是 mDNS TXT 广播的 deviceId。
            手动 IP 绑定的条目是 IP，取不到可用后缀。

    Returns:
        四位小写后缀；取不到时返回空串。
    """
    candidates: list[str] = []
    parts = str(device_id or "").split("|")
    if len(parts) >= 2:
        # parts[0] 是无线、parts[1] 是有线，有线优先
        candidates.extend((parts[1], parts[0]))
    elif parts and parts[0]:
        candidates.append(parts[0])

    for raw in candidates:
        value = raw.strip()
        # 带点的可能是 IP 或域名，12 位纯数字的 IP 会被误判成 MAC
        if not value or "." in value:
            continue
        mac = _mac_hex(value)
        if mac:
            return mac[-4:]

    # 新版条目 device_id 是 mDNS TXT id（deviceId），不是 MAC：
    # 直接取后四位，保证多台电视各自一个仪表盘入口。
    raw = str(device_id or "").split("|")[0].strip()
    if raw and "." not in raw and len(raw) >= 4:
        return raw[-4:].lower()
    return ""


def build_dashboard_url_path(device_id: str | None) -> str:
    """按 MAC 后四位生成每台电视独立的 url_path（多台电视各占一个侧边栏入口）."""
    suffix = mac_suffix(device_id)
    return f"{DASHBOARD_NEW_URL_PATH}-{suffix}" if suffix else DASHBOARD_NEW_URL_PATH

