/**
 * HisenseHome 自定义遥控器卡片
 *
 * 用法：
 *   type: custom:hisense_home-remote
 *   entity: remote.hitv_xxxx
 *   # 可选：如果 media_player 实体 ID 不是简单的 remote. → media_player. 替换
 *   # media_player: media_player.hitv_xxxx
 */
const HTV_IMG_VER = "v2";
const htvImg = (name) => `/local/hisense_home/remote/${name}.png?${HTV_IMG_VER}`;

// 页签选中态记忆：同一浏览器再次打开仪表盘时停留在上次的页签
const HTV_TAB_STORAGE_KEY = "hisense_home:tab";

// 电视离线（remote 实体为 unavailable）时的统一提示。
// 按键发不出去的唯一原因是电视端 MQTT 服务不可达，绝大多数是电视已关机
// 或与 Home Assistant 不在同一局域网。
const HTV_OFFLINE_HINT =
  "设备已离线，请确保 Home Assistant 与电视处于同一局域网，打开电视后再试。";

// toast 停留时长：够看清整句，又不至于挡住下面的按键
const HTV_TOAST_DURATION = 5000;

// 浮层 toast 的 id / 类名。用自研浮层而不是 HA 自带的 hass-notification：
// 后者是单行 nowrap 的底部黑条，长文案在小屏手机上会溢出屏幕两侧。
const HTV_TOAST_ID = "hisense-home-toast";
const HTV_TOAST_STYLE_ID = "hisense-home-toast-style";

// 模块级单例：连点按键时只更新同一条提示并重新计时，不再叠加多条
let htvToastTimer = null;

function htvInjectToastStyle() {
  if (!document.body || document.getElementById(HTV_TOAST_STYLE_ID)) return;
  const style = document.createElement("style");
  style.id = HTV_TOAST_STYLE_ID;
  style.textContent = `
    .hisense-home-toast {
      position: fixed;
      left: 50%;
      bottom: calc(32px + env(safe-area-inset-bottom, 0px));
      transform: translateX(-50%);
      max-width: min(88vw, 420px);
      box-sizing: border-box;
      padding: 10px 14px;
      border-radius: 12px;
      background: rgba(0, 0, 0, 0.82);
      color: #fff;
      font-size: 13px;
      line-height: 1.45;
      text-align: center;
      /* 超宽文案换行并居中，避免小屏被裁掉 */
      white-space: normal;
      word-break: break-word;
      /* 纯提示：不拦截点击，连点按键不会点到提示本身 */
      pointer-events: none;
      box-shadow: 0 4px 16px rgba(0, 0, 0, 0.25);
      z-index: 9999;
      opacity: 0;
      transition: opacity 0.18s ease;
    }
    .hisense-home-toast[data-visible="true"] {
      opacity: 1;
    }
  `;
  document.body.appendChild(style);
}

/** 显示一条提示；同一时刻全局只有一条，重复调用只刷新文案与倒计时. */
function htvShowToast(message) {
  if (!document.body) return;
  htvInjectToastStyle();

  let el = document.getElementById(HTV_TOAST_ID);
  if (!el) {
    el = document.createElement("div");
    el.id = HTV_TOAST_ID;
    el.className = "hisense-home-toast";
    el.setAttribute("role", "status");
    el.setAttribute("aria-live", "polite");
    document.body.appendChild(el);
  }
  el.textContent = message;
  el.dataset.visible = "true";

  clearTimeout(htvToastTimer);
  htvToastTimer = setTimeout(() => {
    const current = document.getElementById(HTV_TOAST_ID);
    if (!current) return;
    current.dataset.visible = "false";
    // 淡出结束后移除，避免 body 上长期挂一个不可见节点
    setTimeout(() => current.remove(), 250);
  }, HTV_TOAST_DURATION);
}

class HisenseHomeRemoteCard extends HTMLElement {
  constructor() {
    super();
    this._config = {};
    this._hass = null;
    this._wrapper = null;
    this._appsSignature = "";
    this._activeTab = "remote";
    try {
      const saved = window.localStorage.getItem(HTV_TAB_STORAGE_KEY);
      if (saved === "apps" || saved === "remote") this._activeTab = saved;
    } catch (ignored) {
      /* 隐私模式禁用 localStorage 时忽略 */
    }
    console.log("[hisense_home] custom element constructed");
  }

  setConfig(config) {
    console.log("[hisense_home] setConfig:", JSON.stringify(config));
    if (!config || !config.entity) {
      throw new Error("请配置 entity（remote 实体 ID）");
    }
    this._config = config;
    // 把渲染异常转成卡片内的可见文本，而不是让 Lovelace 只显示"配置错误"
    try {
      this._render();
    } catch (err) {
      this._renderError(err, "setConfig");
    }
  }

  set hass(hass) {
    this._hass = hass;
    console.log("[hisense_home] set hass, entity=", this._config.entity, "states keys count=", Object.keys(hass.states || {}).length);
    // 应用列表变化时局部刷新底部应用宫格，避免整卡重绘
    if (this._config.entity && this._wrapper) {
      try {
        const sig = this._appsListSignature();
        if (sig !== this._appsSignature) {
          this._appsSignature = sig;
          this._renderApps();
        }
      } catch (err) {
        console.error("[hisense_home] _renderApps failed", err);
      }
    }
  }

  connectedCallback() {
    try {
      this._render();
    } catch (err) {
      this._renderError(err, "connectedCallback");
    }
  }

  _renderError(err, where) {
    const message = err && err.message ? err.message : String(err);
    console.error(`[hisense_home] render failed at ${where}:`, err);
    try {
      const root = this.shadowRoot || this.attachShadow({ mode: "open" });
      root.innerHTML = "";
      const box = document.createElement("div");
      box.style.cssText =
        "padding:12px;font-size:12px;line-height:1.5;color:#b00020;" +
        "white-space:pre-wrap;word-break:break-all;";
      box.textContent =
        `[hisense_home-remote] ${where} 渲染失败：${message}`;
      root.appendChild(box);
    } catch (ignored) {
      /* shadow root 不可用时只能依赖 console */
    }
  }

  _render() {
    if (!this._config.entity) return;
    const entityId = this._config.entity;

    const style = document.createElement("style");
    style.textContent = `
      :host {
        display: block;
        --htv-text: var(--primary-text-color, #333333);
        --htv-muted: var(--secondary-text-color, #888888);
        --htv-gap: 16px;
        /* 禁止长按选中文字 / 弹出系统长按菜单，避免按住按键时出现异常暗块与提示 */
        -webkit-user-select: none;
        user-select: none;
        -webkit-touch-callout: none;
        -webkit-tap-highlight-color: transparent;
      }
      .htv-remote {
        display: flex;
        flex-direction: column;
        align-items: center;
        gap: var(--htv-gap);
        padding: 20px 16px 28px;
        font-family: var(--paper-font-body1_-_font-family, inherit);
        color: var(--htv-text);
        /* 去掉 control_page.png 背景图，避免自带阴影/圆角；遥控器按钮直接浮在视图背景上 */
        background: transparent;
        border-radius: 0;
        min-height: 560px;
      }
      .htv-row {
        display: flex;
        justify-content: space-between;
        align-items: flex-start;
        width: 100%;
        max-width: 360px;
        gap: 12px;
      }
      .htv-row-2 {
        justify-content: center;
        gap: 32px;
      }
      .htv-cell {
        display: flex;
        flex-direction: column;
        align-items: center;
        /* 图标与文字的间距完全由 .htv-label 的 margin 控制，这里不留额外间隙 */
        gap: 0;
        flex: 1;
      }
      .htv-img-btn {
        position: relative;
        width: 64px;
        height: 64px;
        border-radius: 50%;
        border: none;
        background: transparent;
        padding: 0;
        cursor: pointer;
        -webkit-tap-highlight-color: transparent;
        transition: transform 0.06s ease;
      }
      .htv-img-btn:active, .htv-img-btn.active {
        transform: scale(0.96);
      }
      /* 素材已裁紧并对齐：圆形占画布 92%，normal/pressed 渲染尺寸一致，
         直接 100% 铺满按钮即可，不会在按钮里留下空白把文字推远。 */
      .htv-img-btn img {
        position: absolute;
        top: 0;
        right: 0;
        bottom: 0;
        left: 0;
        width: 100%;
        height: 100%;
        object-fit: contain;
        display: block;
        pointer-events: none;
      }
      .htv-label {
        font-size: 0.8rem;
        /* 收掉行高带来的上下留白，紧贴图标下沿 */
        line-height: 1;
        margin-top: 6px;
        color: var(--htv-muted);
        text-align: center;
        white-space: nowrap;
        text-shadow: 0 1px 2px rgba(255,255,255,0.8);
      }
      /* 顶部页签：遥控器 / 应用，切换时只显示一个面板，避免上下滑动 */
      .htv-tabs {
        display: flex;
        width: 100%;
        max-width: 360px;
        border-bottom: 1px solid var(--divider-color, rgba(0, 0, 0, 0.12));
      }
      .htv-tabs[hidden] {
        display: none;
      }
      .htv-tab {
        flex: 1;
        position: relative;
        padding: 10px 0 8px;
        border: none;
        background: transparent;
        color: var(--htv-muted);
        font-family: inherit;
        font-size: 0.95rem;
        cursor: pointer;
        -webkit-tap-highlight-color: transparent;
      }
      .htv-tab.active {
        color: var(--htv-text);
        font-weight: 500;
      }
      .htv-tab.active::after {
        content: "";
        position: absolute;
        left: 30%;
        right: 30%;
        bottom: 0;
        height: 2px;
        border-radius: 2px;
        background: var(--accent-color, var(--htv-text));
      }
      .htv-pane {
        display: flex;
        flex-direction: column;
        align-items: center;
        gap: var(--htv-gap);
        width: 100%;
      }
      .htv-pane[hidden] {
        display: none;
      }
      /* 应用宫格：5 列。列间距收到 8px（原来是 12px）换出第五列的宽度，
         行间距保持 14px，避免上下两行图标显得拥挤。 */
      .htv-apps {
        width: 100%;
        max-width: 400px;
        display: grid;
        grid-template-columns: repeat(5, 1fr);
        column-gap: 8px;
        row-gap: 14px;
      }
      .htv-app {
        display: flex;
        flex-direction: column;
        align-items: center;
        gap: 6px;
        background: transparent;
        border: none;
        padding: 0;
        cursor: pointer;
        -webkit-tap-highlight-color: transparent;
        transition: transform 0.06s ease;
      }
      .htv-app:active, .htv-app.active {
        transform: scale(0.94);
      }
      /* 5 列时单格约 72px，图标略缩到 52px 才不会顶到相邻列 */
      .htv-app-icon {
        width: 52px;
        height: 52px;
        border-radius: 15px;
        object-fit: cover;
        display: block;
      }
      .htv-app-name {
        font-size: 0.75rem;
        line-height: 1.2;
        color: var(--htv-text);
        text-align: center;
        max-width: 100%;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
      }
      .htv-volume {
        position: relative;
        width: 180px;
        height: 64px;
        flex: 0 0 auto;
      }
      /* 素材已裁掉药丸下方的大片投影（原图 579×270 → 579×182），
         这里按容器等比 contain 即可，不再放大超出容器。 */
      .htv-volume img {
        position: absolute;
        top: 0;
        right: 0;
        bottom: 0;
        left: 0;
        width: 100%;
        height: 100%;
        object-fit: contain;
        pointer-events: none;
      }
      .htv-volume-zone {
        position: absolute;
        top: 0;
        bottom: 0;
        background: transparent;
        cursor: pointer;
        -webkit-tap-highlight-color: transparent;
        touch-action: manipulation;
        -webkit-user-select: none;
        user-select: none;
        -webkit-touch-callout: none;
      }
      /* 按压反馈由 volume_m / volume_mute / volume_p 素材提供，
         不再叠加半透明黑底，避免出现一块暗色区域。 */
      .htv-volume-minus { left: 0; width: 33%; border-radius: 32px 0 0 32px; }
      .htv-volume-mute   { left: 33%; width: 34%; }
      .htv-volume-plus   { right: 0; width: 33%; border-radius: 0 32px 32px 0; }
      .htv-dpad {
        position: relative;
        width: 280px;
        height: 280px;
        border-radius: 48px;
        background-image: url('/local/hisense_home/remote/control_normal.png?${HTV_IMG_VER}');
        background-size: contain;
        background-repeat: no-repeat;
        background-position: center;
        transition: background-image 0.08s ease;
        flex-shrink: 0;
      }
      .htv-dpad-zone {
        position: absolute;
        display: flex;
        align-items: center;
        justify-content: center;
        cursor: pointer;
        border-radius: 50%;
        background: transparent;
        -webkit-tap-highlight-color: transparent;
        transition: background 0.08s ease;
      }
      /* 方向键/OK 只通过整体背景图切换给出反馈，不叠加额外选中蒙层 */
      .htv-dpad-zone:active, .htv-dpad-zone.active {
        background: transparent;
      }
      .htv-dpad-up    { top: 2%; left: 50%; transform: translateX(-50%); width: 34%; height: 26%; }
      .htv-dpad-down  { bottom: 2%; left: 50%; transform: translateX(-50%); width: 34%; height: 26%; }
      .htv-dpad-left  { left: 2%; top: 50%; transform: translateY(-50%); width: 26%; height: 34%; }
      .htv-dpad-right { right: 2%; top: 50%; transform: translateY(-50%); width: 26%; height: 34%; }
      .htv-dpad-ok    { top: 50%; left: 50%; transform: translate(-50%, -50%); width: 42%; height: 42%; }
    `;

    const root = this.shadowRoot || this.attachShadow({ mode: "open" });
    root.innerHTML = "";
    root.appendChild(style);

    const wrapper = document.createElement("div");
    wrapper.className = "htv-remote";

    // 顶部页签：遥控器 / 应用（没有应用列表时整条隐藏）
    const tabs = document.createElement("div");
    tabs.className = "htv-tabs";
    const remoteTab = this._makeTab("遥控器", "remote");
    const appsTab = this._makeTab("应用", "apps");
    tabs.appendChild(remoteTab);
    tabs.appendChild(appsTab);

    // 面板一：遥控器按键区
    const remotePane = document.createElement("div");
    remotePane.className = "htv-pane htv-pane-remote";

    // 第一行：电源 | 音量 pill | 空白占位
    const row1 = document.createElement("div");
    row1.className = "htv-row";
    const powerBtn = this._makeImgBtn("电源", "shut_down", entityId, () => { this._togglePower(entityId); });
    powerBtn.title = "电视在线时发送电源键（开关机切换）";
    row1.appendChild(powerBtn);
    row1.appendChild(this._makeVolumePill(entityId));
    row1.appendChild(this._makeSpacer());

    // 第二行：信号源 | 设置
    const row2 = document.createElement("div");
    row2.className = "htv-row htv-row-2";
    row2.appendChild(this._makeImgBtn("信号源", "signal", entityId, { domain: "remote", service: "send_command", command: "KEY_SOURCE" }));
    row2.appendChild(this._makeImgBtn("设置", "settings", entityId, { domain: "remote", service: "send_command", command: "KEY_SETTINGS" }));

    // 方向键盘（图片背景 + 透明热区）
    const dpad = this._makeDpad(entityId);

    // 底部：返回 | 首页 | 菜单
    const row3 = document.createElement("div");
    row3.className = "htv-row";
    row3.appendChild(this._makeImgBtn("返回", "back", entityId, { domain: "remote", service: "send_command", command: "KEY_BACK" }));
    row3.appendChild(this._makeImgBtn("首页", "home", entityId, { domain: "remote", service: "send_command", command: "KEY_HOME" }));
    row3.appendChild(this._makeImgBtn("菜单", "menu", entityId, { domain: "remote", service: "send_command", command: "KEY_MENU" }));

    remotePane.appendChild(row1);
    remotePane.appendChild(row2);
    remotePane.appendChild(dpad);
    remotePane.appendChild(row3);

    // 面板二：应用宫格（由 _renderApps 填充）
    const appsPane = document.createElement("div");
    appsPane.className = "htv-pane htv-pane-apps";

    wrapper.appendChild(tabs);
    wrapper.appendChild(remotePane);
    wrapper.appendChild(appsPane);

    root.appendChild(wrapper);
    this._wrapper = wrapper;
    this._tabsEl = tabs;
    this._remoteTab = remoteTab;
    this._appsTab = appsTab;
    this._remotePane = remotePane;
    this._appsPane = appsPane;
    this._switchTab(this._activeTab);
    this._renderApps();
  }

  _makeTab(label, name) {
    const tab = document.createElement("button");
    tab.className = "htv-tab";
    tab.setAttribute("type", "button");
    tab.textContent = label;
    tab.addEventListener("click", () => this._switchTab(name));
    return tab;
  }

  _switchTab(name) {
    if (!this._remotePane || !this._appsPane) return;
    // 电视还没上报应用列表时不允许停留在应用页
    if (name === "apps" && this._appsTab && this._appsTab.hidden) {
      name = "remote";
    }
    this._activeTab = name;
    const isApps = name === "apps";
    this._remotePane.hidden = isApps;
    this._appsPane.hidden = !isApps;
    this._remoteTab.classList.toggle("active", !isApps);
    this._appsTab.classList.toggle("active", isApps);
    try {
      window.localStorage.setItem(HTV_TAB_STORAGE_KEY, name);
    } catch (ignored) {
      /* 隐私模式禁用 localStorage 时忽略 */
    }
  }

  _makeSpacer() {
    const cell = document.createElement("div");
    cell.className = "htv-cell";
    cell.style.visibility = "hidden";
    const btn = document.createElement("div");
    btn.className = "htv-img-btn";
    cell.appendChild(btn);
    return cell;
  }

  _makeImgBtn(label, name, entityId, action) {
    const cell = document.createElement("div");
    cell.className = "htv-cell";

    const btn = document.createElement("button");
    btn.className = "htv-img-btn";
    btn.setAttribute("type", "button");
    btn.setAttribute("aria-label", label);

    const img = document.createElement("img");
    img.src = htvImg(`${name}_normal`);
    img.alt = label;
    img.draggable = false;
    btn.appendChild(img);

    const labelEl = document.createElement("div");
    labelEl.className = "htv-label";
    labelEl.textContent = label;

    cell.appendChild(btn);
    cell.appendChild(labelEl);

    if (!action) return cell;

    this._bindPress(btn, () => {
      if (typeof action === "function") {
        action();
        return;
      }
      this._callService(action.domain, action.service, action.command, entityId);
    }, {
      onActivate: () => { img.src = htvImg(`${name}_pressed`); },
      onDeactivate: () => { img.src = htvImg(`${name}_normal`); },
    });

    return cell;
  }

  _togglePower(entityId) {
    const stateObj = this._hass && this._hass.states[entityId];
    const isOn = !!stateObj && stateObj.state === "on";
    console.log("[hisense_home] _togglePower entity=", entityId, "state=", stateObj ? stateObj.state : "NO_STATE", "isOn=", isOn);
    if (!isOn) {
      // 电视关机后 HomeLink 内嵌 MQTT Broker 不存在，按键无法送达；
      // 本集成不提供远程开机能力，直接提示用户。
      this._notifyOffline();
      return;
    }
    // 在线时发 KEY_POWER，电视侧是开关机切换语义
    this._callService("remote", "turn_off", null, entityId);
  }

  /** 实体状态是否为不可用（unavailable / unknown）；实体不存在返回 false. */
  _entityUnavailable(entityId) {
    const stateObj = this._hass && this._hass.states
      ? this._hass.states[entityId]
      : null;
    if (!stateObj) return false;
    return stateObj.state === "unavailable" || stateObj.state === "unknown";
  }

  /** 卡片主实体（remote）是否离线：不存在或不可用都算. */
  _remoteOffline() {
    const entityId = this._config.entity;
    if (!entityId || !this._hass || !this._hass.states) return true;
    return !this._hass.states[entityId] || this._entityUnavailable(entityId);
  }

  /** 弹「设备已离线」提示. */
  _notifyOffline() {
    this._notify(HTV_OFFLINE_HINT);
  }

  /**
   * 弹出提示。
   *
   * 走自研浮层（见 htvShowToast）：水平居中、超长自动换行、全局单例。
   * 不用 HA 的 hass-notification——它是单行 nowrap 的黑条，长文案在小屏会溢出，
   * 且每次调用都新增一条，连点会叠成一片。
   */
  _notify(message) {
    console.log("[hisense_home] toast:", message);
    htvShowToast(message);
  }

  _makeVolumePill(entityId) {
    const cell = document.createElement("div");
    cell.className = "htv-cell";
    // 音量 pill 宽度固定（180px），不参与 flex 拉伸，左右两个功能键平分剩余空间。
    cell.style.flex = "0 0 auto";

    const wrapper = document.createElement("div");
    wrapper.className = "htv-volume";

    const img = document.createElement("img");
    img.src = htvImg("volume_normal");
    img.alt = "音量";
    img.draggable = false;
    wrapper.appendChild(img);

    const setImg = (src) => { img.src = src; };

    const minus = document.createElement("div");
    minus.className = "htv-volume-zone htv-volume-minus";
    minus.setAttribute("role", "button");
    minus.setAttribute("aria-label", "音量减");
    this._bindPress(minus, () => {
      this._callService("remote", "send_command", "KEY_VOLUMEDOWN", entityId);
    }, {
      onActivate: () => setImg(htvImg("volume_m")),
      onDeactivate: () => setImg(htvImg("volume_normal")),
    });

    const mute = document.createElement("div");
    mute.className = "htv-volume-zone htv-volume-mute";
    mute.setAttribute("role", "button");
    mute.setAttribute("aria-label", "静音");
    this._bindPress(mute, () => {
      this._callService("remote", "send_command", "KEY_MUTE", entityId);
    }, {
      onActivate: () => setImg(htvImg("volume_mute")),
      onDeactivate: () => setImg(htvImg("volume_normal")),
    });

    const plus = document.createElement("div");
    plus.className = "htv-volume-zone htv-volume-plus";
    plus.setAttribute("role", "button");
    plus.setAttribute("aria-label", "音量加");
    this._bindPress(plus, () => {
      this._callService("remote", "send_command", "KEY_VOLUMEUP", entityId);
    }, {
      onActivate: () => setImg(htvImg("volume_p")),
      onDeactivate: () => setImg(htvImg("volume_normal")),
    });

    wrapper.appendChild(minus);
    wrapper.appendChild(mute);
    wrapper.appendChild(plus);
    cell.appendChild(wrapper);

    return cell;
  }

  _makeDpad(entityId) {
    const dpad = document.createElement("div");
    dpad.className = "htv-dpad";

    const zones = [
      { cls: "htv-dpad-up", command: "KEY_UP", img: "control_up" },
      { cls: "htv-dpad-left", command: "KEY_LEFT", img: "control_left" },
      { cls: "htv-dpad-ok", command: "KEY_OK", img: "control_center" },
      { cls: "htv-dpad-right", command: "KEY_RIGHT", img: "control_right" },
      { cls: "htv-dpad-down", command: "KEY_DOWN", img: "control_down" },
    ];

    zones.forEach((z) => {
      const zone = document.createElement("div");
      zone.className = `htv-dpad-zone ${z.cls}`;
      zone.setAttribute("role", "button");
      zone.setAttribute("tabindex", "0");
      zone.setAttribute("aria-label", z.command);

      this._bindPress(zone, () => {
        this._callService("remote", "send_command", z.command, entityId);
      }, {
        onActivate: () => { dpad.style.backgroundImage = `url('${htvImg(z.img)}')`; },
        onDeactivate: () => { dpad.style.backgroundImage = `url('${htvImg("control_normal")}')`; },
      });

      dpad.appendChild(zone);
    });

    return dpad;
  }

  _mediaPlayerEntityId() {
    if (this._config.media_player) return this._config.media_player;
    const remoteId = this._config.entity;
    if (remoteId && remoteId.startsWith("remote.")) {
      return remoteId.replace("remote.", "media_player.");
    }
    return null;
  }

  _currentApps() {
    const mpId = this._mediaPlayerEntityId();
    if (!mpId || !this._hass) return [];
    const state = this._hass.states[mpId];
    return (state && state.attributes && state.attributes.apps) || [];
  }

  _appsListSignature() {
    return this._currentApps()
      .map((a) => `${a.package}:${a.icon_url || ""}`)
      .join("|");
  }

  _renderApps() {
    if (!this._appsPane) return;
    const apps = this._currentApps();

    // 无应用列表时：清空应用面板，并整条隐藏页签（只剩一个页面就没必要分 tab）
    if (!apps.length) {
      this._appsPane.innerHTML = "";
      this._appsTab.hidden = true;
      this._tabsEl.hidden = true;
      if (this._activeTab === "apps") this._switchTab("remote");
      return;
    }

    this._appsTab.hidden = false;
    this._tabsEl.hidden = false;

    let grid = this._appsPane.querySelector(".htv-apps");
    if (!grid) {
      grid = document.createElement("div");
      grid.className = "htv-apps";
      this._appsPane.appendChild(grid);
    }

    grid.innerHTML = "";
    const mpId = this._mediaPlayerEntityId();
    apps.forEach((app) => grid.appendChild(this._makeAppBtn(app, mpId)));
  }

  _makeAppBtn(app, mpId) {
    const btn = document.createElement("button");
    btn.className = "htv-app";
    btn.setAttribute("type", "button");
    btn.setAttribute("aria-label", app.name);

    const img = document.createElement("img");
    img.className = "htv-app-icon";
    img.src = app.icon_url || htvImg("menu_normal");
    img.alt = app.name;
    img.loading = "lazy";

    const name = document.createElement("div");
    name.className = "htv-app-name";
    name.textContent = app.name;

    btn.appendChild(img);
    btn.appendChild(name);

    this._bindPress(btn, () => {
      this._callService("media_player", "select_source", { source: app.name }, mpId);
    });
    return btn;
  }

  _bindPress(el, callback, opts = {}) {
    const isNativeButton = el.tagName === "BUTTON";
    const activate = () => {
      el.classList.add("active");
      if (opts.onActivate) opts.onActivate();
    };
    const deactivate = () => {
      el.classList.remove("active");
      if (opts.onDeactivate) opts.onDeactivate();
    };

    // 命令只在 click 里发一次。
    // 旧实现同时绑了 pointerdown / touchstart / click，一次点击会触发 2~3 次：
    // 鼠标是 pointerdown+click，触摸是 pointerdown+touchstart+click，
    // 表现为同一条指令被执行多次。
    const onPress = (e) => {
      console.log("[hisense_home] press event:", e.type, "on", el.getAttribute("aria-label") || el.className);
      activate();
      callback();
      setTimeout(deactivate, 120);
    };
    el.addEventListener("click", onPress);

    // 按下/抬起的视觉反馈：只切换高亮，不发命令
    el.addEventListener("pointerdown", activate);
    el.addEventListener("pointerup", deactivate);
    el.addEventListener("pointerleave", deactivate);
    el.addEventListener("pointercancel", deactivate);

    // 键盘：原生 button 的 Enter/Space 会自动合成 click，只给 div[role=button] 补
    if (!isNativeButton) {
      el.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          onPress(e);
        }
      });
    }
  }

  _callService(domain, service, payload, entityId) {
    console.log("[hisense_home] _callService domain=", domain, "service=", service, "payload=", payload, "entityId=", entityId, "hass ready=", !!this._hass);
    if (!this._hass) {
      this._notifyOffline();
      return;
    }
    // 离线拦截要放在前端：HA 核心对 unavailable 实体会直接拒绝标准实体服务，
    // 集成侧方法根本不会执行，只在日志里留一条 WARNING，用户看到的就是「点了没反应」。
    // 判据以卡片主实体（remote）为准——media_player 没有 available 属性，
    // 电视离线时它仍是 on/off，不能用来判断在线状态。
    const offlineEntity = this._remoteOffline()
      ? this._config.entity
      : this._entityUnavailable(entityId)
      ? entityId
      : null;
    if (offlineEntity) {
      console.log("[hisense_home] 实体离线，跳过服务调用", offlineEntity);
      this._notifyOffline();
      return;
    }
    const serviceData =
      payload && typeof payload === "object"
        ? payload
        : payload
        ? { command: payload }
        : {};
    this._hass.callService(domain, service, serviceData, { entity_id: entityId });
  }

  getCardSize() {
    return 8;
  }
}

// add_extra_js_url 与 lovelace resources 可能各加载一次，重复 define 会抛
// NotSupportedError 并让整套卡片注册回滚，这里做幂等保护。
if (!customElements.get("hisense_home-remote")) {
  customElements.define("hisense_home-remote", HisenseHomeRemoteCard);
}

window.customCards = window.customCards || [];
if (!window.customCards.some((c) => c.type === "hisense_home-remote")) {
  window.customCards.push({
    type: "hisense_home-remote",
    name: "HisenseHome 遥控器",
    description: "Hisense Home 自定义遥控器卡片",
    preview: false,
  });
}
