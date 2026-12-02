"""自动为 Hisense Home 设备创建默认 Lovelace 遥控器视图.

绑定成功后，可在用户选择的 storage 仪表盘视图中添加一个遥控器 section，
避免用户手动复制 YAML。是否添加、添加到哪个仪表盘/视图由 config_flow 中的
用户选择决定。
"""
import inspect
import logging
import re
import shutil
from pathlib import Path

from homeassistant.components.lovelace.const import DOMAIN as LOVELACE_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import (
    CONF_DEVICE_ID,
    DOMAIN,
    REMOTE_IMAGE_DIR,
    REMOTE_IMAGE_NORMAL,
    REMOTE_IMAGE_URL_PREFIX,
    REMOTE_IMAGES,
)

_LOGGER = logging.getLogger(__name__)

# 组件目录绝对路径，用于定位随集成打包的遥控器圆盘图片
_COMPONENT_DIR = Path(__file__).resolve().parent

DASHBOARD_VIEW_TITLE = "电视遥控"
DASHBOARD_VIEW_PATH = "tv_remote"

# 遥控器视图套用的主题名（定义在 <config>/themes/hisense_home.yaml）。
DASHBOARD_THEME = "hisense_home"

# 应用宫格视图套用的主题名：仅去掉圆角、边框和阴影，保留默认背景，
# 避免图片本身有圆角时与卡片圆角形成「两个圆角」。
DASHBOARD_APPS_THEME = "hisense_home-apps"

# 应用宫格默认视图（与遥控器视图分开，避免主题冲突）
DASHBOARD_APPS_VIEW_TITLE = "电视应用"
DASHBOARD_APPS_VIEW_PATH = "tv_apps"

# 标识「在此仪表盘下新建视图」的特殊值
VIEW_PATH_AUTO = "__auto__"

# 绑定流程里「新建一个独立仪表盘」的选项值。
# 选中后先建一个 storage 仪表盘（标题按「<DLNA 名称>遥控器 (<MAC 后四位>)」生成，
# url_path 为 /tv-remote-<MAC 后四位>），再把遥控器卡片写进去，避免写进用户已有
# 仪表盘导致侧边栏出现同名重复入口。
# 注：HA 的仪表盘更新接口不允许改 url_path，所以这里在建盘时一次性定好。
DASHBOARD_NEW_ID = "__new__"
# 兜底路径：取不到 MAC 时退回 /tv-remote（旧版本建盘也是这个路径，
# 存量条目会被 _async_create_own_dashboard_card 识别后继续复用）。
DASHBOARD_NEW_URL_PATH = "tv-remote"
DASHBOARD_NEW_VIEW_TITLE = "电视遥控"
DASHBOARD_NEW_VIEW_PATH = "remote"

# 新建仪表盘的命名口径：<DLNA 电视名称>遥控器 (<MAC 后四位>)
# 后缀取有线网卡 MAC 后四位，没有有线时取无线，都没有则省略括号。
DASHBOARD_TITLE_SUFFIX = "遥控器"
FALLBACK_DEVICE_NAME = "电视"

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
    """取用于区分设备的 MAC 后四位（有线优先，其次无线）.

    Args:
        device_id: 配置项 device_id。DLNA 配对成功时为
            "macWifi|macEthernet"（见 discovery.parse_mac_identity）；
            手动 IP 绑定的条目是 IP / uuid，取不到 MAC。

    Returns:
        四位小写十六进制；取不到合法 MAC 时返回空串。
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
    return ""


def build_dashboard_url_path(device_id: str | None) -> str:
    """按 MAC 后四位生成每台电视独立的 url_path（多台电视各占一个侧边栏入口）."""
    suffix = mac_suffix(device_id)
    return f"{DASHBOARD_NEW_URL_PATH}-{suffix}" if suffix else DASHBOARD_NEW_URL_PATH


def _sync_ensure_remote_images(src_dir: Path, dst_dir: Path) -> tuple[bool, list[str]]:
    """同步执行图片部署，返回 (是否至少更新一张, 缺失文件列表).

    所有文件 I/O 放在本同步函数内，由 async_ensure_remote_images 通过
    async_add_executor_job 调用，避免在 HA 事件循环中直接做同步读文件。
    """
    if not src_dir.exists():
        return False, ["源目录不存在"]

    try:
        dst_dir.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        return False, [f"创建目标目录失败: {err}"]

    updated = False
    missing: list[str] = []
    for filename in REMOTE_IMAGES:
        src = src_dir / filename
        dst = dst_dir / filename
        if not src.exists():
            missing.append(str(src))
            continue
        try:
            if not dst.exists() or dst.read_bytes() != src.read_bytes():
                shutil.copy2(src, dst)
                updated = True
        except OSError:
            missing.append(str(src))

    return updated, missing


async def async_ensure_remote_images(hass: HomeAssistant) -> bool:
    """把集成自带的遥控器圆盘图片复制到 <config>/www/hisense_home/remote/.

    复制前比较文件内容，避免无变化时重复写入。失败只记日志，不影响后续
    卡片创建（可能前端显示图片 404）。

    Returns:
        True 表示至少成功部署了一张图片。
    """
    src_dir = _COMPONENT_DIR / "images" / "remote"
    dst_dir = Path(hass.config.path("www")) / REMOTE_IMAGE_DIR

    updated, missing = await hass.async_add_executor_job(
        _sync_ensure_remote_images, src_dir, dst_dir
    )

    if missing:
        for item in missing:
            _LOGGER.warning("[Dashboard] 遥控器图片缺失/复制失败: %s", item)
    if updated:
        _LOGGER.debug("[Dashboard] 已部署/更新遥控器图片到 %s", dst_dir)

    return updated


async def async_create_remote_dashboard_card(
    hass: HomeAssistant,
    entry: ConfigEntry,
    entity_id: str,
    device_name: str,
    dashboard_id: str | None = None,
    view_path: str | None = None,
    new_view_title: str | None = None,
    new_view_path: str | None = None,
) -> bool:
    """为指定 remote 实体在 storage 仪表盘中创建/追加遥控器 section.

    行为：
      - 若传入 dashboard_id，则只操作该仪表盘；否则遍历所有可用 storage 仪表盘。
      - 若传入 view_path 为具体路径，则把 section 放到该视图；若为 None 或
        VIEW_PATH_AUTO，则在没有可用视图时新建视图，否则复用第一个视图。
      - 当需要新建视图时，优先使用 new_view_title/new_view_path；未提供则使用
        默认的「电视遥控」标题和路径。
      - 若目标视图中已存在该实体的遥控器 section，则替换而非重复添加。

    Returns:
        True 表示至少一个仪表盘已更新，False 表示本次未处理（可重试）。
    """
    _LOGGER.info(
        "[Dashboard] 开始为 %s (%s) 创建遥控器卡片", device_name, entity_id
    )

    # 先把随集成打包的遥控器图片部署到 www，让 picture-elements 能引用
    await async_ensure_remote_images(hass)

    # 「新建独立仪表盘」不走候选匹配：先建盘，再按固定视图路径写入
    if dashboard_id == DASHBOARD_NEW_ID:
        return await _async_create_own_dashboard_card(
            hass, entry, entity_id, device_name
        )

    candidates = _get_storage_dashboard_candidates(hass)
    _LOGGER.info(
        "[Dashboard] 候选仪表盘: %s, 目标 dashboard_id=%s",
        [dash_id for dash_id, _ in candidates] if candidates else None,
        dashboard_id,
    )
    if candidates is None:
        return False

    # 如果用户指定了 dashboard_id，只操作该仪表盘
    if dashboard_id is not None:
        target = next(
            ((dash_id, dash) for dash_id, dash in candidates if dash_id == dashboard_id),
            None,
        )
        if target is None:
            _LOGGER.warning(
                "[Dashboard] 未找到指定的仪表盘 %s，跳过", dashboard_id
            )
            return False
        _LOGGER.info(
            "[Dashboard] 匹配到目标仪表盘: %s", target[0]
        )
        candidates = [target]

    updated_any = False
    for dash_id, dash in candidates:
        updated = await _async_update_dashboard(
            hass,
            entry,
            dash_id,
            dash,
            entity_id,
            device_name,
            view_path=view_path,
            new_view_title=new_view_title,
            new_view_path=new_view_path,
        )
        if updated:
            updated_any = True

    return updated_any


async def async_delete_remote_dashboard_card(
    hass: HomeAssistant,
    entity_id: str,
) -> bool:
    """删除指定 remote 实体在 storage 仪表盘中对应的遥控器 section.

    只会删除由本集成生成的 section（通过 entity_id + 典型按键指令识别），
    不会删除整个视图，避免误删用户手动添加的其他卡片。

    Returns:
        True 表示至少一个仪表盘已清理，False 表示未找到或清理失败。
    """
    _LOGGER.info("[Dashboard] 开始清理 %s 的遥控器卡片", entity_id)

    candidates = _get_storage_dashboard_candidates(hass)
    if candidates is None:
        return False

    deleted_any = False
    for dash_id, dash in candidates:
        deleted = await _async_delete_from_dashboard(
            dash_id, dash, entity_id
        )
        if deleted:
            deleted_any = True

    return deleted_any


async def async_get_dashboard_choices(
    hass: HomeAssistant,
) -> list[dict[str, str]]:
    """收集所有可用 storage 仪表盘，供 config_flow 选择.

    过滤策略仪表盘：
      - 系统「地图」等 strategy 仪表盘不支持普通 sections/views，直接排除。
      - 首页「概览」已由 HA 内置 strategy 仪表盘（/home/overview）渲染，不在
        本列表里，也无法写入卡片。

    Returns:
        每个元素包含 dashboard_id、dashboard_title、label。
    """
    candidates = _get_storage_dashboard_candidates(hass)
    if candidates is None:
        return []

    choices: list[dict[str, str]] = []
    for dash_id, dash in candidates:
        # 先尝试加载配置，判断是否为 strategy 仪表盘
        try:
            config = await dash.async_load(False)
        except Exception:  # noqa: BLE001
            config = None

        is_strategy = isinstance(config, dict) and config.get("strategy")
        if is_strategy:
            _LOGGER.debug(
                "[Dashboard] 跳过 strategy 仪表盘: %s (%s)",
                dash_id,
                config["strategy"],
            )
            continue

        dash_title = _dashboard_display_title(dash_id, dash)
        choices.append({
            "dashboard_id": dash_id,
            "dashboard_title": dash_title,
            "label": f"{dash_title} ({dash_id})",
        })

    return choices


async def async_get_view_choices(
    hass: HomeAssistant,
    dashboard_id: str,
) -> list[dict[str, str]]:
    """收集指定 storage 仪表盘下的所有视图，供 config_flow 第二级选择.

    Returns:
        每个元素包含 view_path、view_title、label。
    """
    candidates = _get_storage_dashboard_candidates(hass)
    if candidates is None:
        return []

    target = next(
        (dash for dash_id, dash in candidates if dash_id == dashboard_id),
        None,
    )
    if target is None:
        return []

    try:
        config = await target.async_load(False)
        if config is None:
            config = {}
    except Exception:  # noqa: BLE001
        config = {}

    choices: list[dict[str, str]] = []
    for view in config.get("views") or []:
        if not isinstance(view, dict):
            continue
        view_path = view.get("path") or view.get("title")
        view_title = view.get("title") or view_path or "未命名视图"
        if not view_path:
            continue
        choices.append({
            "view_path": str(view_path),
            "view_title": str(view_title),
            "label": str(view_title),
        })

    return choices


async def async_create_new_dashboard(
    hass: HomeAssistant,
    title: str,
    url_path: str,
) -> object | None:
    """创建一个新的 storage dashboard 并返回其 LovelaceStorage 对象.

    Args:
        title: 仪表盘侧边栏标题。
        url_path: 仪表盘 URL 路径（必须包含连字符“-”，否则 HA 校验会失败；
                 若希望使用单个单词，需传 allow_single_word）。

    Returns:
        新创建的 dashboard 对象；失败返回 None。
    """
    from homeassistant.components.lovelace.const import (
        CONF_ALLOW_SINGLE_WORD,
        CONF_ICON,
        CONF_TITLE,
        CONF_URL_PATH,
        DOMAIN as LOVELACE_DOMAIN,
        LOVELACE_DATA,
    )
    from homeassistant.components.lovelace.dashboard import (
        DashboardsCollection,
        LovelaceStorage,
    )

    lovelace_data = hass.data.get(LOVELACE_DATA)
    if lovelace_data is None:
        _LOGGER.warning("[Dashboard] Lovelace 尚未加载，无法新建仪表盘")
        return None

    # 已经存在同 url_path 的仪表盘时直接复用，避免重复建盘报「url 已存在」
    existing = lovelace_data.dashboards.get(url_path)
    if existing is not None:
        _LOGGER.info("[Dashboard] 仪表盘 %s 已存在，直接复用", url_path)
        return existing

    dashboards_collection = DashboardsCollection(hass)
    await dashboards_collection.async_load()

    try:
        await dashboards_collection.async_create_item({
            CONF_ALLOW_SINGLE_WORD: True,
            CONF_ICON: "mdi:remote-tv",
            CONF_TITLE: title,
            CONF_URL_PATH: url_path,
        })
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning("[Dashboard] 创建仪表盘失败: %s", exc)
        return None

    # async_create_item 会触发原 DashboardsCollection 的 listener，
    # 新的 dashboard 对象应已被注册到 hass.data[LOVELACE_DATA].dashboards。
    new_dashboard = lovelace_data.dashboards.get(url_path)
    if new_dashboard is None:
        # 兜底：手动构造 LovelaceStorage 并注册 panel，避免 listener 时序异常
        new_dashboard = LovelaceStorage(
            hass,
            {
                "id": url_path,
                CONF_URL_PATH: url_path,
                CONF_TITLE: title,
                CONF_ICON: "mdi:remote-tv",
            },
        )
        lovelace_data.dashboards[url_path] = new_dashboard

        try:
            from homeassistant.components import frontend
            from homeassistant.components.lovelace.const import (
                DEFAULT_ICON,
                MODE_STORAGE,
            )

            if not frontend.async_panel_exists(hass, url_path):
                frontend.async_register_built_in_panel(
                    hass,
                    LOVELACE_DOMAIN,
                    frontend_url_path=url_path,
                    require_admin=False,
                    show_in_sidebar=True,
                    sidebar_title=title,
                    sidebar_icon="mdi:remote-tv",
                    config={"mode": MODE_STORAGE},
                )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "[Dashboard] 为新仪表盘 %s 注册侧边栏入口失败: %s",
                url_path, exc,
            )

    _LOGGER.info("[Dashboard] 已新建仪表盘 %s (%s)", url_path, title)
    return new_dashboard


def _dashboard_display_title(dashboard_id: str, dash: object) -> str:
    """返回仪表盘用于展示给用户的标题.

    storage 仪表盘的标题存在 lovelace_dashboards 条目里（即 LovelaceStorage.config
    的 title），不再硬编码任何中文名。
    """
    config = getattr(dash, "config", None) or {}
    return (
        config.get("title")
        or getattr(dash, "url_path", None)
        or dashboard_id
    )


def _get_storage_dashboard_candidates(
    hass: HomeAssistant,
) -> list[tuple[str, object]] | None:
    """收集所有可用的 storage 仪表盘候选.

    只返回 lovelace_dashboards 里真实登记的 storage 仪表盘：
      - dashboards[None] 是 HA 为向后兼容保留的「默认仪表盘」对象，HA 2026.2
        起首页概览由内置 strategy 仪表盘（/home/overview）渲染，写进 [None]
        前端根本不显示，因此不再作为写入候选。
      - strategy 仪表盘由调用方按 config 里的 strategy 字段再过滤。

    Returns:
        候选列表；若 Lovelace 未加载或无可用仪表盘则返回 None。
    """
    lovelace_data = hass.data.get(LOVELACE_DOMAIN)
    if lovelace_data is None:
        _LOGGER.warning("[Dashboard] Lovelace 尚未加载，跳过")
        return None

    dashboards = getattr(lovelace_data, "dashboards", {})
    if not dashboards:
        _LOGGER.warning("[Dashboard] 未找到任何仪表盘")
        return None

    _LOGGER.info("[Dashboard] 可用仪表盘: %s", list(dashboards.keys()))

    candidates: list[tuple[str, object]] = []
    for dash_id, dash in dashboards.items():
        if dash_id is None:
            continue
        if getattr(dash, "mode", None) == "storage":
            candidates.append((str(dash_id), dash))

    if not candidates:
        _LOGGER.warning("[Dashboard] 未找到可用的 storage 仪表盘")
        return None

    return candidates


async def _async_create_own_dashboard_card(
    hass: HomeAssistant,
    entry: ConfigEntry,
    entity_id: str,
    device_name: str,
) -> bool:
    """新建独立遥控器仪表盘并写入遥控器卡片.

    仪表盘名称按「<DLNA 电视名称>遥控器 (<MAC 后四位>)」生成，url_path 也带上
    MAC 后四位（/tv-remote-<后四位>/remote），这样每台电视各占一个侧边栏入口。
    早期版本固定写 /tv-remote，若该盘里已有本实体的卡片就继续复用它（只改标题），
    避免升级后侧边栏出现两个入口。
    """
    device_id = entry.data.get(CONF_DEVICE_ID)

    title = build_dashboard_title(device_name, device_id)
    url_path = build_dashboard_url_path(device_id)

    if url_path != DASHBOARD_NEW_URL_PATH and await _async_dashboard_has_remote_card(
        hass, DASHBOARD_NEW_URL_PATH, entity_id
    ):
        _LOGGER.info(
            "[Dashboard] 存量仪表盘 %s 已含 %s 的卡片，继续复用并更新标题",
            DASHBOARD_NEW_URL_PATH, entity_id,
        )
        url_path = DASHBOARD_NEW_URL_PATH

    dash = await async_create_new_dashboard(hass, title, url_path)
    if dash is None:
        return False

    # 标题口径可能随版本变化（例如新增 MAC 后四位），每次写入时对齐一次
    await _async_sync_dashboard_title(hass, url_path, title)

    return await _async_update_dashboard(
        hass,
        entry,
        url_path,
        dash,
        entity_id,
        device_name,
        view_path=DASHBOARD_NEW_VIEW_PATH,
        new_view_title=DASHBOARD_NEW_VIEW_TITLE,
        new_view_path=DASHBOARD_NEW_VIEW_PATH,
    )


async def _async_dashboard_has_remote_card(
    hass: HomeAssistant,
    url_path: str,
    entity_id: str,
) -> bool:
    """判断指定仪表盘里是否已有本集成为该实体生成的遥控器卡片."""
    lovelace_data = hass.data.get(LOVELACE_DOMAIN)
    dashboards = getattr(lovelace_data, "dashboards", {}) if lovelace_data else {}
    dash = dashboards.get(url_path)
    if dash is None:
        return False

    try:
        config = await dash.async_load(False)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("[Dashboard] 读取仪表盘 %s 失败: %s", url_path, exc)
        return False
    if not isinstance(config, dict):
        return False

    for view in config.get("views", []):
        if not isinstance(view, dict):
            continue
        for section in view.get("sections", []):
            if _is_remote_section(section, entity_id):
                return True
    return False


async def _async_sync_dashboard_title(
    hass: HomeAssistant,
    url_path: str,
    title: str,
) -> None:
    """把自动创建的仪表盘标题同步成当前命名口径（幂等）.

    标题存在 lovelace_dashboards 条目里，只能走 DashboardsCollection 更新；
    url_path 不支持修改，因此只改标题。失败只记日志，不影响后续写卡片。
    """
    from homeassistant.components.lovelace.const import CONF_TITLE
    from homeassistant.components.lovelace.dashboard import DashboardsCollection

    lovelace_data = hass.data.get(LOVELACE_DOMAIN)
    dashboards = getattr(lovelace_data, "dashboards", {}) if lovelace_data else {}
    current = _dashboard_display_title(url_path, dashboards.get(url_path, {}))
    if current == title:
        return

    try:
        collection = DashboardsCollection(hass)
        await collection.async_load()
        # storage 里的标题才是权威值（内存中的 LovelaceStorage.config 可能仍是旧值）
        items = collection.async_items() or {}
        item = items.get(url_path) or {}
        if (item.get(CONF_TITLE) or current) == title:
            return
        result = collection.async_update_item(url_path, {CONF_TITLE: title})
        # HA 不同版本的 update_item 既可能是回调式也可能是协程，两种都兼容
        if inspect.isawaitable(result):
            await result
        current = item.get(CONF_TITLE) or current
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning(
            "[Dashboard] 更新仪表盘 %s 标题为「%s」失败: %s", url_path, title, exc
        )
        return

    _LOGGER.info(
        "[Dashboard] 仪表盘 %s 标题已更新: %s -> %s", url_path, current, title
    )


async def _async_update_dashboard(
    hass: HomeAssistant,
    entry: ConfigEntry,
    dash_id: str,
    dash: object,
    entity_id: str,
    device_name: str,
    view_path: str | None = None,
    new_view_title: str | None = None,
    new_view_path: str | None = None,
) -> bool:
    """尝试更新单个仪表盘，返回是否成功。"""
    _LOGGER.info("[Dashboard] 处理仪表盘: %s", dash_id)

    try:
        config = await dash.async_load(False)
        _LOGGER.info(
            "[Dashboard] 仪表盘 %s async_load 结果类型: %s, 是否含 strategy: %s",
            dash_id,
            type(config).__name__,
            isinstance(config, dict) and config.get("strategy") is not None,
        )
        if config is None:
            config = {}
    except Exception as exc:  # noqa: BLE001
        exc_name = type(exc).__name__
        if exc_name == "ConfigNotFound":
            config = {"views": []}
            _LOGGER.info("[Dashboard] 仪表盘 %s 尚无配置，将新建", dash_id)
        else:
            _LOGGER.warning(
                "[Dashboard] 仪表盘 %s 加载失败: %s (%s)",
                dash_id,
                exc_name,
                exc,
            )
            return False

    # strategy 仪表盘（如系统「地图」、内置 /home 概览）没有可写的 sections
    # 结构，直接跳过；默认概览已由前端 strategy 自己渲染，不再尝试接管。
    if isinstance(config, dict) and config.get("strategy"):
        _LOGGER.warning(
            "[Dashboard] 仪表盘 %s 为 strategy 类型 (%s)，无法添加遥控器卡片",
            dash_id, config["strategy"],
        )
        return False

    # 仪表盘标题存在 lovelace_dashboards 条目里，旧配置里的 title 已不再渲染，
    # 这里不再注入任何兜底标题。
    if not isinstance(config, dict):
        config = {}
    views = list(config.get("views", []))

    # 确定目标视图：
    # 1. 若指定了具体 view_path 且存在，则使用它；
    # 2. 若 view_path 为 VIEW_PATH_AUTO 或没有可用视图，则新建视图；
    # 3. 否则复用第一个已有视图。
    created_view = False
    view_index = None
    if view_path and view_path != VIEW_PATH_AUTO:
        for idx, view in enumerate(views):
            if isinstance(view, dict) and view.get("path") == view_path:
                view_index = idx
                _LOGGER.info(
                    "[Dashboard] 使用仪表盘 %s 的视图 path=%s", dash_id, view_path
                )
                break
        if view_index is None:
            _LOGGER.warning(
                "[Dashboard] 仪表盘 %s 中未找到 path=%s 的视图，将新建",
                dash_id, view_path,
            )

    if view_index is None:
        if view_path == VIEW_PATH_AUTO or not views:
            view_title = new_view_title or DASHBOARD_VIEW_TITLE
            view_path_value = new_view_path or DASHBOARD_VIEW_PATH
            views.append({
                "title": view_title,
                "path": view_path_value,
                "type": "sections",
                "sections": [],
            })
            view_index = len(views) - 1
            created_view = True
            _LOGGER.info(
                "[Dashboard] 在仪表盘 %s 新建视图 %s (%s)",
                dash_id, view_path_value, view_title,
            )
        else:
            view_index = 0
            _LOGGER.info("[Dashboard] 使用仪表盘 %s 的第一个视图", dash_id)

    view = views[view_index]
    if not isinstance(view, dict):
        _LOGGER.warning("[Dashboard] 仪表盘 %s 视图格式异常，跳过", dash_id)
        return False

    # 确保是 sections 视图
    if view.get("type") != "sections":
        view.pop("cards", None)
        view["type"] = "sections"
        view["sections"] = []
        created_view = True

    sections = list(view.get("sections", []))

    # 查找是否已存在该实体的 section（兼容旧版 type: grid section 与新版嵌套 grid card）
    existing_index = None
    for idx, section in enumerate(sections):
        if isinstance(section, dict) and _section_contains_entity(section, entity_id):
            existing_index = idx
            break

    # 查找同配置项的 media_player 实体，让前端卡片能直接读到应用列表
    entry_data = hass.data[DOMAIN][entry.entry_id]
    mp_entity_id = entry_data.get("media_player_entity_id")
    if not mp_entity_id:
        ent_reg = er.async_get(hass)
        for e in ent_reg.entities.values():
            if e.config_entry_id == entry.entry_id and e.entity_id.startswith(
                "media_player."
            ):
                mp_entity_id = e.entity_id
                break

    remote_section = _build_custom_remote_section(
        entity_id, device_name, mp_entity_id
    )

    if existing_index is not None:
        _LOGGER.info(
            "[Dashboard] 仪表盘 %s 中实体 %s 已存在遥控器卡片，替换",
            dash_id,
            entity_id,
        )
        sections[existing_index] = remote_section
    else:
        _LOGGER.info(
            "[Dashboard] 仪表盘 %s 中为实体 %s 追加遥控器卡片",
            dash_id,
            entity_id,
        )
        sections.append(remote_section)

    view["theme"] = DASHBOARD_THEME
    view["sections"] = sections
    views[view_index] = view
    config["views"] = views

    _LOGGER.info(
        "[Dashboard] 准备保存仪表盘 %s，当前共 %s 个视图，目标视图索引 %s, "
        "视图 type=%s",
        dash_id, len(views), view_index, view.get("type"),
    )

    try:
        await dash.async_save(config)
        if created_view:
            _LOGGER.info(
                "[Dashboard] 已在仪表盘 %s 创建新视图 path=%s",
                dash_id, view.get("path"),
            )
        else:
            _LOGGER.info(
                "[Dashboard] 已更新仪表盘 %s 的目标视图 path=%s",
                dash_id, view.get("path"),
            )
        return True
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning(
            "[Dashboard] 保存仪表盘 %s 失败: %s (%s)",
            dash_id,
            type(exc).__name__,
            exc,
        )
        return False


async def _async_delete_from_dashboard(
    dash_id: str,
    dash: object,
    entity_id: str,
) -> bool:
    """尝试从单个仪表盘中清理指定实体的遥控器 section，返回是否成功。"""
    _LOGGER.info("[Dashboard] 清理仪表盘: %s", dash_id)

    try:
        config = await dash.async_load(False)
        if config is None:
            config = {}
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning(
            "[Dashboard] 仪表盘 %s 加载失败: %s (%s)",
            dash_id,
            type(exc).__name__,
            exc,
        )
        return False

    views = list(config.get("views", []))
    changed = False

    for view in views:
        if not isinstance(view, dict):
            continue
        sections = list(view.get("sections", []))
        original_len = len(sections)
        sections = [
            section for section in sections
            if not (
                isinstance(section, dict)
                and _is_remote_section(section, entity_id)
            )
        ]
        if len(sections) < original_len:
            view["sections"] = sections
            changed = True
            _LOGGER.info(
                "[Dashboard] 已从仪表盘 %s 的视图中移除 %s 的遥控器 section",
                dash_id,
                entity_id,
            )

    if not changed:
        _LOGGER.info(
            "[Dashboard] 仪表盘 %s 中未找到 %s 的遥控器 section", dash_id, entity_id
        )
        return True

    config["views"] = views
    try:
        await dash.async_save(config)
        _LOGGER.info("[Dashboard] 已保存清理后的仪表盘 %s", dash_id)
        return True
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning(
            "[Dashboard] 保存清理后的仪表盘 %s 失败: %s (%s)",
            dash_id,
            type(exc).__name__,
            exc,
        )
        return False


def _is_remote_section(section: dict, entity_id: str) -> bool:
    """判断 section 是否是由本集成为指定实体生成的遥控器 section.

    识别条件：
      1. section 中包含该 entity_id；
      2. section 中包含本集成遥控器特有的指令（如 KEY_OK 或 remote.turn_off），
         或是新版自定义卡片 "custom:hisense_home-remote"。
    这样可以避免误删用户手动添加的同名实体卡片。
    """
    section_str = str(section)
    if entity_id not in section_str:
        return False
    if "custom:hisense_home-remote" in section_str:
        return True
    remote_markers = ("KEY_OK", "remote.turn_off", "KEY_VOLUMEUP", "KEY_VOLUMEDOWN")
    return any(marker in section_str for marker in remote_markers)


def _section_contains_entity(section: dict, entity_id: str) -> bool:
    """递归检查 section 配置中是否已包含指定 entity_id。"""
    if not isinstance(section, dict):
        return False
    section_str = str(section)
    if entity_id in section_str:
        return True
    for value in section.values():
        if isinstance(value, list):
            for item in value:
                if _section_contains_entity(item, entity_id):
                    return True
        elif isinstance(value, dict):
            if _section_contains_entity(value, entity_id):
                return True
    return False


def _build_custom_remote_section(
    entity_id: str, title: str, media_player_entity_id: str | None = None
) -> dict:
    """构建使用自定义前端卡片的遥控器 section。

    该 section 只包含一个 custom:hisense_home-remote 卡片，由集成自带的
    frontend/hisense_home.js 渲染，支持自定义按压反馈、应用列表和更紧凑的布局。
    """
    card: dict = {
        "type": "custom:hisense_home-remote",
        "entity": entity_id,
    }
    if media_player_entity_id:
        card["media_player"] = media_player_entity_id
    return {
        # 分组标题只显示 DLNA 名称：自动名「电视 192.168.50.132」里的 IP
        # 会随 DHCP 变化，不适合作为长期标题
        "title": display_device_name(title),
        "cards": [card],
    }


async def async_patch_remote_card_media_player(
    hass: HomeAssistant,
    entry: ConfigEntry,
    media_player_entity_id: str,
    remote_entity_id: str | None = None,
) -> bool:
    """为已存在的 custom:hisense_home-remote 卡片补写 media_player 字段.

    remote 实体创建时 media_player 实体尚未就绪，所以卡片配置里可能只写了
    entity。本函数在 media_player 实体加载后被调用，把 media_player 实体 ID
    回填到同一张卡片配置中，让前端能读到应用列表。
    """
    candidates = _get_storage_dashboard_candidates(hass)
    if candidates is None:
        return False

    # 如果没拿到 remote_entity_id，从实体注册表按 config_entry_id 反查
    if not remote_entity_id:
        ent_reg = er.async_get(hass)
        for e in ent_reg.entities.values():
            if e.config_entry_id == entry.entry_id and e.entity_id.startswith(
                "remote."
            ):
                remote_entity_id = e.entity_id
                break
    if not remote_entity_id:
        _LOGGER.debug(
            "[Dashboard] 找不到 %s 的 remote 实体，无法补写 media_player",
            entry.entry_id,
        )
        return False

    patched_any = False
    for dash_id, dash in candidates:
        try:
            config = await dash.async_load(False)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug(
                "[Dashboard] 加载仪表盘 %s 失败，跳过补写 media_player: %s",
                dash_id, exc,
            )
            continue
        if config is None:
            continue

        patched = False
        for view in config.get("views", []):
            if not isinstance(view, dict):
                continue
            for section in view.get("sections", []):
                if not isinstance(section, dict):
                    continue
                for card in section.get("cards", []):
                    if (
                        isinstance(card, dict)
                        and card.get("type") == "custom:hisense_home-remote"
                        and card.get("entity") == remote_entity_id
                        and card.get("media_player") != media_player_entity_id
                    ):
                        card["media_player"] = media_player_entity_id
                        patched = True

        if patched:
            try:
                await dash.async_save(config)
                _LOGGER.info(
                    "[Dashboard] 已为 %s 补写 media_player=%s",
                    remote_entity_id, media_player_entity_id,
                )
                patched_any = True
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning(
                    "[Dashboard] 补写 %s 的 media_player 失败: %s",
                    remote_entity_id, exc,
                )

    return patched_any


async def async_create_apps_dashboard_card(
    hass: HomeAssistant,
    entry: ConfigEntry,
    media_entity_id: str,
    apps: list[dict],
    device_name: str,
    dashboard_id: str | None = None,
    view_path: str | None = None,
    new_view_title: str | None = None,
    new_view_path: str | None = None,
) -> bool:
    """为指定 media_player 实体在 storage 仪表盘中创建/追加应用宫格 section.

    行为与 async_create_remote_dashboard_card 保持一致：
      - 去重依据改为 media_player.play_media 动作
      - section 内使用 grid card + button 卡片展示应用
    """
    _LOGGER.info(
        "[Dashboard] 开始为 %s (%s) 创建应用卡片", device_name, media_entity_id
    )

    candidates = _get_storage_dashboard_candidates(hass)
    if candidates is None:
        return False

    if dashboard_id is not None:
        target = next(
            ((dash_id, dash) for dash_id, dash in candidates if dash_id == dashboard_id),
            None,
        )
        if target is None:
            _LOGGER.warning(
                "[Dashboard] 未找到指定的仪表盘 %s，跳过", dashboard_id
            )
            return False
        candidates = [target]

    updated_any = False
    for dash_id, dash in candidates:
        updated = await _async_update_apps_dashboard(
            dash_id,
            dash,
            media_entity_id,
            device_name,
            apps,
            view_path=view_path,
            new_view_title=new_view_title,
            new_view_path=new_view_path,
        )
        if updated:
            updated_any = True

    return updated_any


async def async_delete_apps_dashboard_card(
    hass: HomeAssistant,
    media_entity_id: str,
) -> bool:
    """删除指定 media_player 实体在 storage 仪表盘中对应的应用宫格 section.

    只会删除由本集成生成的 section（通过 entity_id + media_player.play_media 识别）。
    """
    _LOGGER.info("[Dashboard] 开始清理 %s 的应用卡片", media_entity_id)

    candidates = _get_storage_dashboard_candidates(hass)
    if candidates is None:
        return False

    deleted_any = False
    for dash_id, dash in candidates:
        deleted = await _async_delete_apps_from_dashboard(
            dash_id, dash, media_entity_id
        )
        if deleted:
            deleted_any = True

    return deleted_any


async def _async_update_apps_dashboard(
    dash_id: str,
    dash: object,
    media_entity_id: str,
    device_name: str,
    apps: list[dict],
    view_path: str | None = None,
    new_view_title: str | None = None,
    new_view_path: str | None = None,
) -> bool:
    """尝试更新单个仪表盘的应用 section，返回是否成功."""
    _LOGGER.info("[Dashboard] 处理仪表盘 %s 的应用卡片", dash_id)

    try:
        config = await dash.async_load(False)
        if config is None:
            config = {}
    except Exception as exc:  # noqa: BLE001
        exc_name = type(exc).__name__
        if exc_name == "ConfigNotFound":
            config = {"views": []}
            _LOGGER.info("[Dashboard] 仪表盘 %s 尚无配置，将新建", dash_id)
        else:
            _LOGGER.warning(
                "[Dashboard] 仪表盘 %s 加载失败: %s (%s)",
                dash_id,
                exc_name,
                exc,
            )
            return False

    # strategy 仪表盘处理：与遥控器卡片逻辑保持一致，一律跳过
    if isinstance(config, dict) and config.get("strategy"):
        _LOGGER.warning(
            "[Dashboard] 仪表盘 %s 为 strategy 类型 (%s)，无法添加应用卡片",
            dash_id, config["strategy"],
        )
        return False

    if not isinstance(config, dict):
        config = {}
    views = list(config.get("views", []))

    # 应用宫格默认和遥控器放在同一个视图，主题冲突通过卡片级 theme 解决。
    # 1. 先确定目标视图：自动模式用 tv_remote；指定模式按 view_path。
    created_view = False
    view_index = None
    target_path = view_path if view_path and view_path != VIEW_PATH_AUTO else DASHBOARD_VIEW_PATH
    for idx, view in enumerate(views):
        if isinstance(view, dict) and view.get("path") == target_path:
            view_index = idx
            _LOGGER.info(
                "[Dashboard] 使用仪表盘 %s 的视图 path=%s", dash_id, target_path
            )
            break

    if view_index is None:
        view_title = new_view_title or DASHBOARD_VIEW_TITLE
        view_path_value = new_view_path or DASHBOARD_VIEW_PATH
        views.append({
            "title": view_title,
            "path": view_path_value,
            "type": "sections",
            "sections": [],
        })
        view_index = len(views) - 1
        created_view = True
        _LOGGER.info(
            "[Dashboard] 在仪表盘 %s 新建视图 %s (%s)",
            dash_id, view_path_value, view_title,
        )

    # 2. 清理非目标视图中包含该 media_entity_id 的旧应用 section。
    for idx, v in enumerate(views):
        if idx == view_index:
            continue
        if not isinstance(v, dict):
            continue
        sections = list(v.get("sections", []))
        original_len = len(sections)
        cleaned_sections = [
            s
            for s in sections
            if not (
                isinstance(s, dict)
                and (
                    _is_apps_section(s, media_entity_id)
                    or _is_legacy_apps_placeholder(s)
                )
            )
        ]
        if len(cleaned_sections) < original_len:
            v["sections"] = cleaned_sections
            _LOGGER.info(
                "[Dashboard] 已从仪表盘 %s 的视图 %s 清理旧应用 section",
                dash_id, v.get("path"),
            )

    view = views[view_index]
    if not isinstance(view, dict):
        _LOGGER.warning("[Dashboard] 仪表盘 %s 视图格式异常，跳过", dash_id)
        return False

    if view.get("type") != "sections":
        view.pop("cards", None)
        view["type"] = "sections"
        view["sections"] = []
        created_view = True

    sections = list(view.get("sections", []))

    existing_index = None
    for idx, section in enumerate(sections):
        if isinstance(section, dict) and _is_apps_section(section, media_entity_id):
            existing_index = idx
            break

    if existing_index is None:
        # 旧版本写下的占位 section 不带实体标记，无法按 entity 归属，
        # 只能按文案识别；这里就地复用它的位置，避免占位与应用宫格并存
        existing_index = next(
            (
                idx
                for idx, section in enumerate(sections)
                if isinstance(section, dict)
                and _is_legacy_apps_placeholder(section)
            ),
            None,
        )
        if existing_index is not None:
            _LOGGER.info(
                "[Dashboard] 仪表盘 %s 中命中旧版应用占位 section，就地替换",
                dash_id,
            )

    apps_section = _build_apps_section(media_entity_id, apps)

    if existing_index is not None:
        _LOGGER.info(
            "[Dashboard] 仪表盘 %s 中实体 %s 已存在应用卡片，替换",
            dash_id,
            media_entity_id,
        )
        sections[existing_index] = apps_section
    else:
        _LOGGER.info(
            "[Dashboard] 仪表盘 %s 中为实体 %s 追加应用卡片",
            dash_id,
            media_entity_id,
        )
        sections.append(apps_section)

    view["theme"] = DASHBOARD_THEME
    view["sections"] = sections
    views[view_index] = view
    config["views"] = views

    try:
        await dash.async_save(config)
        if created_view:
            _LOGGER.info("[Dashboard] 已在仪表盘 %s 创建新视图", dash_id)
        else:
            _LOGGER.info("[Dashboard] 已更新仪表盘 %s 的目标视图", dash_id)
        return True
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning(
            "[Dashboard] 保存仪表盘 %s 失败: %s (%s)",
            dash_id,
            type(exc).__name__,
            exc,
        )
        return False


async def _async_delete_apps_from_dashboard(
    dash_id: str,
    dash: object,
    media_entity_id: str,
) -> bool:
    """尝试从单个仪表盘中清理指定 media_player 实体的应用 section."""
    _LOGGER.info("[Dashboard] 清理仪表盘 %s 的应用卡片", dash_id)

    try:
        config = await dash.async_load(False)
        if config is None:
            config = {}
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning(
            "[Dashboard] 仪表盘 %s 加载失败: %s (%s)",
            dash_id,
            type(exc).__name__,
            exc,
        )
        return False

    views = list(config.get("views", []))
    changed = False

    for view in views:
        if not isinstance(view, dict):
            continue
        sections = list(view.get("sections", []))
        original_len = len(sections)
        sections = [
            section for section in sections
            if not (
                isinstance(section, dict)
                and _is_apps_section(section, media_entity_id)
            )
        ]
        if len(sections) < original_len:
            view["sections"] = sections
            changed = True
            _LOGGER.info(
                "[Dashboard] 已从仪表盘 %s 的视图中移除 %s 的应用 section",
                dash_id,
                media_entity_id,
            )

    if not changed:
        _LOGGER.info(
            "[Dashboard] 仪表盘 %s 中未找到 %s 的应用 section", dash_id, media_entity_id
        )
        return True

    config["views"] = views
    try:
        await dash.async_save(config)
        _LOGGER.info("[Dashboard] 已保存清理后的仪表盘 %s", dash_id)
        return True
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning(
            "[Dashboard] 保存清理后的仪表盘 %s 失败: %s (%s)",
            dash_id,
            type(exc).__name__,
            exc,
        )
        return False


# 应用宫格 section 的实体归属标记：写在 markdown 注释里（前端不渲染）。
# 占位 section 没有任何卡片动作，只能靠这个标记被 _is_apps_section 认出来，
# 否则应用列表到手后会被当成新 section 追加，占位提示永远留在页面上。
APPS_SECTION_MARKER = "hisense_home:apps:"

# 旧版本占位 section 的识别文案（早期写占位时没带实体标记）
_LEGACY_PLACEHOLDER_TEXT = "电视尚未上报应用列表"


def _is_apps_section(section: dict, entity_id: str) -> bool:
    """判断 section 是否是由本集成为指定 media_player 实体生成的应用宫格."""
    section_str = str(section)
    if entity_id not in section_str:
        return False
    # 有卡片时靠动作识别；空列表占位没有动作，靠注释标记识别
    if f"{APPS_SECTION_MARKER}{entity_id}" in section_str:
        return True
    return "media_player.play_media" in section_str


def _is_legacy_apps_placeholder(section: dict) -> bool:
    """判断 section 是否为旧版本写入、未带实体标记的应用占位."""
    section_str = str(section)
    if _LEGACY_PLACEHOLDER_TEXT not in section_str:
        return False
    # 新版占位带标记，走 _is_apps_section 的实体匹配，不在这里处理
    return APPS_SECTION_MARKER not in section_str


def _build_apps_section(media_entity_id: str, apps: list[dict]) -> dict:
    """构建应用宫格 section.

    布局：sections 视图下的普通 section，内部放一张 grid card（columns=4）。
      - 电视回推了图标（已落盘到 <config>/www/hisense_home/apps）→
        用 picture-entity 卡片展示图标 + 应用名；
      - 没有图标 → 退回 button 卡片（mdi:application + 应用名）。
    两种卡片的 tap_action 都调 media_player.play_media 启动对应应用。

    卡片类型选择说明：
      旧版 HA 的 type: image 卡片已被新版前端移除（会渲染成「配置错误」），
      type: picture 则只显示图片、不带文字。
      这里用 picture-entity：它支持 image 指定图片、name 覆盖标题、
      show_name 在底部显示应用名，同时支持 tap_action，是同时满足
      「真实图标 + 应用名 + 可点击」的标准卡片。
      entity 填本设备的 media_player 仅用于撑起卡片与状态判断，
      show_state: false 避免把播放状态显示出来。
    """
    if not apps:
        return {
            "title": "应用",
            "cards": [
                {
                    "type": "markdown",
                    # 开头是不可见的注释标记（markdown 不渲染 HTML 注释）：
                    # 让占位 section 也能被 _is_apps_section 按实体识别，
                    # 应用列表到手后直接被替换，而不是再追加一个新 section
                    "content": (
                        f"<!-- {APPS_SECTION_MARKER}{media_entity_id} "
                        "media_player.play_media -->\n"
                        "电视尚未上报应用列表。请确认 HomeLink 已运行，"
                        "或调用 `hisense_home.refresh_apps` 重新获取。"
                    ),
                }
            ],
        }

    app_cards = []
    for app in apps:
        tap_action = {
            "action": "perform-action",
            "perform_action": "media_player.play_media",
            "target": {"entity_id": media_entity_id},
            # 字段名必须用 media_content_type / media_content_id：
            # 这是 media_player.play_media 服务 schema 实际接受的字段。
            # media_type / media_id 只是核心转发给实体方法时的形参名，
            # 写进卡片 data 会被服务校验拒绝（not a valid option）。
            # 两者分工：卡片 = 旧名（对外契约），实体 = 新名（内部签名）。
            "data": {
                "media_content_type": "app",
                "media_content_id": app["package"],
            },
        }
        icon_url = app.get("icon_url")
        if icon_url:
            app_cards.append({
                "type": "picture-entity",
                "entity": media_entity_id,
                "image": icon_url,
                "name": app["name"],
                "show_name": True,
                "show_state": False,
                "fit_mode": "contain",
                "tap_action": tap_action,
                # 卡片级主题：去掉 picture-entity 的边框、圆角和阴影，
                # 避免图标自带圆角与卡片圆角重叠成「两个圆角」。
                "theme": "hisense_home-apps",
            })
        else:
            app_cards.append({
                "type": "button",
                "icon": "mdi:application",
                "name": app["name"],
                "tap_action": tap_action,
            })

    # 原生 grid 卡片内部间距无法通过主题调整；改用 horizontal-stack 组合，
    # 配合 horizontal-stack-card-gap 主题变量实现图标间距。
    # 每行固定 4 个，不足时用透明空白占位补齐，避免最后一行图标变宽。
    columns = 4
    blank_card = {
        "type": "button",
        "icon": "mdi:blank",
        "name": "",
        "show_name": False,
        "theme": "hisense_home-blank",
        "tap_action": {"action": "none"},
    }
    rows = []
    for i in range(0, len(app_cards), columns):
        row = app_cards[i:i + columns]
        while len(row) < columns:
            row.append(blank_card)
        rows.append({
            "type": "horizontal-stack",
            "cards": row,
        })

    return {
        "title": "应用",
        # section 级主题：让应用宫格内的 horizontal-stack/vertical-stack
        # 继承 hisense_home-apps 的间距变量（stack 卡片自身不处理卡片级 theme）。
        "theme": "hisense_home-apps",
        "cards": [
            {
                "type": "vertical-stack",
                "cards": rows,
            }
        ],
    }
