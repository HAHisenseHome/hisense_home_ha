"""遥控器卡片的创建/删除/补丁，以及遥控器侧的仪表盘写入.

拆分自原 dashboard.py。这一层负责：
  - 在指定/自动选择的仪表盘视图里写入或删除遥控器 section；
  - 「新建独立仪表盘」的建盘与复用判断；
  - 仪表盘选择项、视图选择项的枚举；
  - 遥控器卡片的 media_player 绑定补丁。

文件底部的 section 判定与构建函数只服务遥控器卡片。
"""
import inspect
import json
import logging
from pathlib import Path

from homeassistant.components.lovelace.const import DOMAIN as LOVELACE_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from ..const import CONF_DEVICE_ID, DOMAIN
from .const import (
    CARD_EXISTS,
    DASHBOARD_EXISTS,
    DASHBOARD_NEW_ID,
    DASHBOARD_NEW_URL_PATH,
    DASHBOARD_NEW_VIEW_PATH,
    DASHBOARD_NEW_VIEW_TITLE,
    DASHBOARD_THEME,
    DASHBOARD_VIEW_PATH,
    DASHBOARD_VIEW_TITLE,
    VIEW_EXISTS,
    VIEW_PATH_AUTO,
)
from .images import async_ensure_remote_images
from .naming import (
    build_dashboard_title,
    build_dashboard_url_path,
    display_device_name,
)

_LOGGER = logging.getLogger(__name__)

async def async_create_remote_dashboard_card(
    hass: HomeAssistant,
    entry: ConfigEntry,
    entity_id: str,
    device_name: str,
    dashboard_id: str | None = None,
    view_path: str | None = None,
    new_view_title: str | None = None,
    new_view_path: str | None = None,
) -> str | None:
    """为指定 remote 实体在 storage 仪表盘中创建/追加遥控器 section.

    行为：
      - 若传入 dashboard_id，则只操作该仪表盘；否则遍历所有可用 storage 仪表盘。
      - 若传入 view_path 为具体路径，则把 section 放到该视图；若为 None 或
        VIEW_PATH_AUTO，则在没有可用视图时新建视图，否则复用第一个视图。
      - 当需要新建视图时，优先使用 new_view_title/new_view_path；未提供则使用
        默认的「电视遥控」标题和路径。
      - 若目标视图中已存在该实体的遥控器 section，则替换而非重复添加。

    Returns:
        写入成功的仪表盘 url_path；None 表示本次未成功（调用方可重试）。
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
        return None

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
            return None
        _LOGGER.info(
            "[Dashboard] 匹配到目标仪表盘: %s", target[0]
        )
        candidates = [target]

    updated_any = False
    used_url_path: str | None = None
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
            if used_url_path is None:
                used_url_path = dash_id

    return used_url_path if updated_any else None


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
        每个元素包含 dashboard_id、url_path、dashboard_title、label。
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
            # config_flow 用 url_path 判定「这台电视的专属盘已存在」，
            # 从而把默认项显示成「使用已有仪表盘」而非「新建」。
            "url_path": getattr(dash, "url_path", None) or dash_id,
            "dashboard_title": dash_title,
            # 只展示标题：url_path 由 HA 自动生成，对用户无意义
            "label": dash_title,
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
        # 兜底：手动构造 LovelaceStorage 并注册 panel，避免 listener 时序异常。
        #
        # 这里的 id 必须用 lovelace_dashboards 里 HA 实际分配的 id，不能写
        # url_path：LovelaceStorage 用 config["id"] 决定落盘文件名
        # （.storage/lovelace.<id>），而 id 是 url_path 的下划线化
        # （tv-remote-4637 → tv_remote_4637）。写成 url_path 会把配置落到
        # .storage/lovelace.<url_path> 这个 HA 永远不会读的孤儿文件里，
        # 表现为「本次运行写入成功，重启 HA 后仪表盘变空」。
        new_dashboard = LovelaceStorage(
            hass,
            {
                "id": _lookup_created_dashboard_id(url_path, dashboards_collection),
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


def _lookup_created_dashboard_id(
    url_path: str,
    dashboards_collection: object,
) -> str:
    """取 HA 为新建仪表盘分配的真实 id.

    id 决定 LovelaceStorage 的落盘文件名（.storage/lovelace.<id>），必须与
    lovelace_dashboards 里登记的条目一致，否则写出来的文件 HA 读不到。
    优先读注册项；读不到时按 HA 的既有规则（url_path 的连字符换下划线）兜底。
    """
    try:
        items = dashboards_collection.async_items()
    except Exception:  # noqa: BLE001
        items = []
    for item in items or []:
        if item.get("url_path") == url_path and item.get("id"):
            return str(item["id"])
    return url_path.replace("-", "_")


async def async_migrate_orphan_lovelace_storage(
    hass: HomeAssistant,
    url_path: str,
) -> bool:
    """把写错文件名的仪表盘配置搬到 HA 真正会读的位置.

    0.9.8 及更早版本在新建仪表盘的兜底分支里把 LovelaceStorage 的 id 写成
    url_path，配置因此落盘为 .storage/lovelace.<url_path>
    （如 lovelace.tv-remote-4637）；HA 读的是 .storage/lovelace.<id>
    （lovelace.tv_remote_4637），于是「绑定完当时看得到卡片、重启后仪表盘
    变空」。这里把孤儿文件搬到正确文件名并改写 key，内容原样保留。

    Returns:
        True 表示发生了迁移（调用方应提示重启 HA 生效）。
    """
    lovelace_data = hass.data.get(LOVELACE_DOMAIN)
    dashboards = getattr(lovelace_data, "dashboards", None) or {}
    dash = dashboards.get(url_path)
    dashboard_id = (getattr(dash, "config", None) or {}).get("id")
    if not dashboard_id or dashboard_id == url_path:
        return False

    storage_dir = Path(hass.config.path(".storage"))
    orphan = storage_dir / f"lovelace.{url_path}"
    target = storage_dir / f"lovelace.{dashboard_id}"
    if not orphan.is_file() or target.exists():
        return False

    try:
        await hass.async_add_executor_job(
            _move_orphan_lovelace_config, orphan, target, str(dashboard_id)
        )
    except (OSError, ValueError) as exc:
        _LOGGER.warning(
            "[Dashboard] 迁移孤儿仪表盘配置 %s 失败: %s", orphan.name, exc
        )
        return False

    _LOGGER.info(
        "[Dashboard] 已把孤儿仪表盘配置 %s 迁移为 %s，重启 HA 后生效",
        orphan.name,
        target.name,
    )
    return True


def _move_orphan_lovelace_config(
    orphan: Path, target: Path, dashboard_id: str
) -> None:
    """改写文件 key 后另存为新文件名（在 executor 中执行）."""
    raw = json.loads(orphan.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        raw["key"] = f"lovelace.{dashboard_id}"
    target.write_text(
        json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    orphan.unlink()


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
) -> str | None:
    """新建独立遥控器仪表盘并写入遥控器卡片.

    仪表盘名称按「<DLNA 电视名称> (<MAC 后四位>)」生成，url_path 也带上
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
        return None

    # 标题口径可能随版本变化（例如新增 MAC 后四位），每次写入时对齐一次
    await _async_sync_dashboard_title(hass, url_path, title)

    updated = await _async_update_dashboard(
        hass,
        entry,
        url_path,
        dash,
        entity_id,
        device_name,
        view_path=DASHBOARD_NEW_VIEW_PATH,
        # 视图标题与侧边栏（仪表盘标题）保持一致，避免左侧显示「TV15 (4637)」
        # 而页面内标题还是「电视遥控」两套文案。
        new_view_title=title,
        new_view_path=DASHBOARD_NEW_VIEW_PATH,
    )
    return url_path if updated else None


async def async_inspect_dashboard_card(
    hass: HomeAssistant,
    url_path: str | None = None,
    entity_id: str | None = None,
    view_path: str | None = None,
) -> dict[str, bool]:
    """只读探测某个仪表盘里本实体遥控器卡片的落地情况.

    重启后的判定需要区分三种「卡不在」：盘没了、视图没了、卡被删了，
    只看「有没有卡」一个布尔值是不够的（首次写入与用户删卡无法分辨）。

    Args:
        url_path: 仪表盘 url_path。
        entity_id: 遥控器实体 ID。
        view_path: 只检查该 path 的视图；None 表示检查所有视图。

    Returns:
        字典，键见 dashboard.const 的 DASHBOARD_EXISTS / VIEW_EXISTS /
        CARD_EXISTS：
          - dashboard_exists: 盘是否仍登记为可用 storage 仪表盘；
          - view_exists: 目标视图是否存在；
          - card_exists: 视图里是否有本集成为该实体生成的遥控器 section。
    """
    result = {DASHBOARD_EXISTS: False, VIEW_EXISTS: False, CARD_EXISTS: False}
    if not url_path or not entity_id:
        return result

    lovelace_data = hass.data.get(LOVELACE_DOMAIN)
    dashboards = getattr(lovelace_data, "dashboards", {}) if lovelace_data else {}
    dash = dashboards.get(url_path)
    if dash is None:
        return result
    result[DASHBOARD_EXISTS] = True

    try:
        config = await dash.async_load(False)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("[Dashboard] 读取仪表盘 %s 失败: %s", url_path, exc)
        return result
    if not isinstance(config, dict):
        return result

    for view in config.get("views") or []:
        if not isinstance(view, dict):
            continue
        if view_path and view.get("path") != view_path:
            continue
        result[VIEW_EXISTS] = True
        for section in view.get("sections") or []:
            if _is_remote_section(section, entity_id):
                result[CARD_EXISTS] = True
                return result
    return result


async def _async_dashboard_has_remote_card(
    hass: HomeAssistant,
    url_path: str,
    entity_id: str,
) -> bool:
    """判断指定仪表盘里是否已有本集成为该实体生成的遥控器卡片."""
    info = await async_inspect_dashboard_card(hass, url_path, entity_id)
    return info[CARD_EXISTS]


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

    # 视图标题对齐仪表盘标题：只在仍是旧默认「电视遥控」时改一次，
    # 用户手动改过的标题不覆盖；url_path 不变，侧边栏入口不受影响。
    desired_view_title = new_view_title or DASHBOARD_VIEW_TITLE
    if (
        view.get("path") in (DASHBOARD_NEW_VIEW_PATH, DASHBOARD_VIEW_PATH)
        and view.get("title") in (DASHBOARD_VIEW_TITLE, DASHBOARD_NEW_VIEW_TITLE)
        and view.get("title") != desired_view_title
    ):
        _LOGGER.info(
            "[Dashboard] 仪表盘 %s 视图标题 %s -> %s",
            dash_id, view.get("title"), desired_view_title,
        )
        view["title"] = desired_view_title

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

