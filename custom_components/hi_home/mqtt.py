"""MQTT 协议层：TLS 上下文、连接参数、绑定握手与长连接客户端.

本模块是集成中唯一直接使用 aiomqtt 的地方，向上只暴露三类入口：
  - async_verify_pin_and_fetch_device_id()：绑定阶段一条连接同时完成
    PIN 凭据校验与 getdeviceinfo 握手。
  - TVMQTTClient：实体运行时持有的长连接，负责订阅与断连检测。
  - build_connect_params()：连接参数契约（协议版本、keepalive、超时、遗嘱），
    绑定握手与长连接共用同一份，避免两处手写参数后各自漂移。

遗嘱只保留 CLOSE，不再发 OPEN：Broker 内嵌在电视里，TCP 断开 / keepalive
超时它第一时间就知道，由 Broker 按遗嘱代发 CLOSE；“上线”无需应用层告知，
HA 也不订阅该主题，所以连接成功后不再向 lastwill 发布任何消息。

mutual TLS 说明：
  电视侧 Broker 使用自签 CA 颁发的服务端证书，且监听 IP 而非域名，因此：
  - 必须 check_hostname=False：Python ssl 默认拒绝把 IP 当作 hostname 校验；
  - 仍需 verify_mode=CERT_REQUIRED：继续校验服务端证书的 CA 链，防中间人；
  - 必须加载客户端证书 + 私钥：电视侧据此验证 HA 身份（mutual TLS）。

PEM 读取是同步阻塞 I/O，直接放在事件循环里会触发 HA 的 blocking call 告警，
所以对外只提供 async_build_ssl_context()，内部转线程池执行。

历史上 config_flow 与 remote 各有一份完全相同的 TLS 构建，TVMQTTClient 又单独
手写过一份连接参数，靠注释约定保持同步；现统一在此，两处各调用一次。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import ssl
import time
from pathlib import Path
from typing import Awaitable, Callable

from aiomqtt import Client, ProtocolVersion, Will

from .const import (
    MQTT_CONNECT_TIMEOUT,
    MQTT_DEVICE_ID_ATTEMPTS,
    MQTT_DEVICE_ID_TIMEOUT,
    MQTT_GET_DEVICE_ID_PAYLOAD,
    MQTT_KEEPALIVE,
    MQTT_LASTWILL_PAYLOAD,
    MQTT_LASTWILL_QOS,
    MQTT_PORT,
    MQTT_PUBLISH_TIMEOUT,
    MQTT_TLS_CA_FILENAME,
    MQTT_TLS_CERT_FILENAME,
    MQTT_TLS_KEY_FILENAME,
    MQTT_TOPIC_GET_DEVICE_ID,
    MQTT_TOPIC_LASTWILL,
    MQTT_TOPIC_UPLINK_WILDCARD,
)

_LOGGER = logging.getLogger(__name__)

# 证书随集成打包，路径以组件目录为基准（本文件即位于组件目录内）
_COMPONENT_DIR = Path(__file__).resolve().parent

CA_PATH = _COMPONENT_DIR / MQTT_TLS_CA_FILENAME
CLIENT_CERT_PATH = _COMPONENT_DIR / MQTT_TLS_CERT_FILENAME
# 证书与私钥合并存放在同一个文件里（参见 const.MQTT_TLS_KEY_FILENAME）
CLIENT_KEY_PATH = _COMPONENT_DIR / MQTT_TLS_KEY_FILENAME

# MQTT 收发日志里 payload 的截断长度。
# 按键/启动应用这类小包会完整打印；app 列表（带 base64 图标）可达数百 KB，
# 只保留开头一小段+总长度，否则会把日志文件写爆。
_LOG_PAYLOAD_LIMIT = 500


def _truncate_for_log(payload: str) -> str:
    """把 payload 截断到日志可接受的长度，并标明被截掉的字数."""
    if len(payload) <= _LOG_PAYLOAD_LIMIT:
        return payload
    return (
        f"{payload[:_LOG_PAYLOAD_LIMIT]}...(+{len(payload) - _LOG_PAYLOAD_LIMIT} chars)"
    )


# 非 JSON 回包里的候选标识字符集。电视端返回的是「二进制头 + 十六进制串」，
# 按最长可打印串兜底；'|' 用于 MAC 组合标识（macWifi|macEthernet）。
_DEVICE_ID_TOKEN_RE = re.compile(rb"[0-9A-Za-z|]{6,}")


def is_device_id_topic(topic: str) -> bool:
    """判断是否 deviceId 回包 topic（只比对末段）.

    新指令集末段是 `deviceinfo`，老固件是 `deviceId`；这里统一"去掉下划线 +
    转小写"后比较，顺带容忍 `device_info` / `deviceInfo` 这类变体——名字对不上
    就等于丢一条回包，代价是 5 秒空等再重连。
    """
    segment = str(topic).rstrip("/").split("/")[-1].replace("_", "").lower()
    return segment in ("deviceinfo", "deviceid")


def parse_device_id_payload(payload: object) -> str | None:
    """从 data/deviceinfo 回包里取出设备标识，取不到时返回 None.

    电视端回包格式并不统一：实测 TV15 固件返回的是
    b"c\\xccc688a1bccd404637"（3 字节二进制头 + 16 位十六进制标识），不是 JSON。
    因此按三级回退解析：
      1) JSON 对象：取 deviceId / device_id 字段；
      2) JSON 字符串：整串就是标识；
      3) 非 JSON：取原始字节里最长的一段 [0-9A-Za-z|]（至少 6 字符）。

    早先只走第 1 级，非 JSON 回包被判成「解析失败」后继续等待，
    要白等满 timeout 才重试，绑定页因此多转十几秒。
    """
    if payload is None:
        return None
    raw = (
        bytes(payload)
        if isinstance(payload, (bytes, bytearray))
        else str(payload).encode("utf-8", errors="replace")
    )

    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except (TypeError, ValueError):
        data = None

    if isinstance(data, dict):
        for key in ("deviceId", "device_id"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None
    if isinstance(data, str):
        return data.strip() or None
    if data is not None:
        return None

    # 回包前缀不固定（实测同一台电视先后回 \x63\xcc 与 \xbe\xac），前缀本身
    # 也可能落在可打印字符区而与标识粘连。标识固定是 16 位小写十六进制且位于
    # 回包尾部，所以用重叠匹配取「最后一段 16 位十六进制」，避免被前缀污染。
    hex_ids = [
        match.group(1)
        for match in re.finditer(rb"(?=([0-9a-fA-F]{16}))", raw)
    ]
    if hex_ids:
        return hex_ids[-1].decode("ascii")

    tokens = _DEVICE_ID_TOKEN_RE.findall(raw)
    if not tokens:
        return None
    return max(tokens, key=len).decode("ascii", errors="replace")


def build_ssl_context() -> ssl.SSLContext:
    """同步构建 SSLContext.

    注意：包含 PEM 同步读取，禁止在事件循环内直接调用，
    外部请使用 async_build_ssl_context()。
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    # 自签证书的 CN/SAN 是 IP 地址，Python ssl 默认不接受 IP 作为 hostname
    ctx.check_hostname = False
    # 关掉 hostname 校验不等于放弃校验：CA 链仍然必须通过
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cafile=str(CA_PATH))
    ctx.load_cert_chain(certfile=str(CLIENT_CERT_PATH), keyfile=str(CLIENT_KEY_PATH))
    return ctx


async def async_build_ssl_context() -> ssl.SSLContext:
    """在线程池构建 SSLContext，避免阻塞 HA 事件循环."""
    return await asyncio.get_running_loop().run_in_executor(None, build_ssl_context)


def missing_cert_files() -> list[str]:
    """返回缺失的证书文件路径列表（供绑定前预检查）.

    证书缺失时 aiomqtt 只会抛一个笼统的 SSL 异常，
    提前检查可以把"证书没随集成部署"和"PIN 错误"区分开。
    """
    return [
        str(path)
        for path in (CA_PATH, CLIENT_CERT_PATH, CLIENT_KEY_PATH)
        if not path.exists()
    ]


def build_connect_params(
    *,
    host: str,
    port: int,
    username: str,
    password: str,
    tls_context: ssl.SSLContext,
    with_will: bool = False,
) -> dict:
    """构建传给 aiomqtt Client 的连接参数字典（试连与长连接共用）.

    协议版本固定为 MQTT 3.1（ProtocolVersion.V31），与电视侧 Broker 保持一致。

    遗嘱：with_will=True 时在 CONNECT 报文里寄存遗嘱 CLOSE，仅在 HA 异常
    断连（TCP 断开 / keepalive 超时）时由 Broker 代发；正常断开走
    DISCONNECT，按 MQTT 规范 Broker 不发遗嘱。试连（绑定校验 PIN）不寄存器遗嘱。
    """
    params: dict = {
        "hostname": host,
        "port": port,
        "username": username,
        "password": password,
        # keepalive：心跳间隔（秒），超时未收到 PINGRESP 则断连
        "keepalive": MQTT_KEEPALIVE,
        # 协议版本：与电视 Broker 约定使用 MQTT 3.1
        "protocol": ProtocolVersion.V31,
        # 连接超时：包含 TLS 握手 + CONNACK 等待，超时后抛异常
        "timeout": MQTT_CONNECT_TIMEOUT,
        # TLS 上下文：已在线程池中构建好，直接传入
        "tls_context": tls_context,
    }
    if with_will:
        # 新指令集：遗嘱 topic 固定，不再按设备拼接
        params["will"] = Will(
            topic=MQTT_TOPIC_LASTWILL,
            payload=MQTT_LASTWILL_PAYLOAD,
            qos=MQTT_LASTWILL_QOS,
        )
    return params


async def async_verify_pin_and_fetch_device_id(
    host: str,
    username: str,
    password: str,
    port: int = MQTT_PORT,
    attempts: int = MQTT_DEVICE_ID_ATTEMPTS,
    timeout: float = MQTT_DEVICE_ID_TIMEOUT,
) -> tuple[bool, str | None]:
    """一条连接同时完成「PIN 凭据校验」与「取电视端 deviceId」.

    绑定流程的唯一握手入口：CONNECT 阶段由电视端 Broker 完成 mutual TLS +
    用户名/密码认证，认证失败等价于 PIN 错误；认证通过后再订阅
    `/hisense_home_ha/smart_box/#` 并发布 getdeviceinfo，等 timeout 秒回包。

    返回值 (pin_ok, device_id)：
      - (False, None)：证书缺失 / 连不上 / 认证失败 —— 对应 invalid_pin
      - (True,  None)：认证通过但电视端没回 deviceId（该固件未实现该指令，
        或回包 topic 不符合约定）—— 由调用方决定去向：mDNS 路径回退到
        TXT id 继续绑定，手填 IP 路径直接中止并提示检查局域网
      - (True,  "…")：正常拿到 deviceId

    重试语义：
      - 认证失败不重试（凭据错了重连多少次都一样），立即返回 invalid_pin。
      - 拿到 deviceId 立刻返回，不再多跑。
      - 只有「认证通过但 timeout 内没等到回包」才重连重试，最多 attempts 次。
        重试不是冗余：订阅与 publish 之间没有等 SUBACK，QoS 0 下若电视端
        回包早于订阅生效，这一条就丢了，重连重发能救回来。

    单条连接完成两件事：早先的实现是「先试连校验 PIN，再新建一条连接取
    deviceId」，两条串行 TLS 握手会让绑定页多等一倍时间。
    """
    # 预检查证书文件是否存在：把"证书没随集成部署"与"PIN 错误"区分开
    missing = missing_cert_files()
    for path in missing:
        _LOGGER.error("TLS cert file missing: %s", path)
    if missing:
        return False, None

    started = time.monotonic()
    tls_context = await async_build_ssl_context()
    pin_ok = False

    for attempt in range(1, attempts + 1):
        params = build_connect_params(
            host=host,
            port=port,
            username=username,
            password=password,
            tls_context=tls_context,
        )
        try:
            async with Client(**params) as client:
                # 走到这里说明 CONNECT 已被 Broker 接受，PIN 派生凭据是对的
                if not pin_ok:
                    pin_ok = True
                    _LOGGER.info(
                        "[绑定] PIN 凭据校验通过 %s:%s（%.1fs），开始 getdeviceinfo 握手",
                        host, port, time.monotonic() - started,
                    )
                await client.subscribe((MQTT_TOPIC_UPLINK_WILDCARD, 0))
                await client.publish(
                    MQTT_TOPIC_GET_DEVICE_ID, MQTT_GET_DEVICE_ID_PAYLOAD, qos=0
                )
                try:
                    async with asyncio.timeout(timeout):
                        async for message in client.messages:
                            topic = str(message.topic)
                            if not is_device_id_topic(topic):
                                continue
                            tv_device_id = parse_device_id_payload(message.payload)
                            if tv_device_id:
                                _LOGGER.info(
                                    "[绑定] 拿到电视端 deviceId=%s（总耗时 %.1fs）",
                                    tv_device_id, time.monotonic() - started,
                                )
                                return True, tv_device_id
                            _LOGGER.warning(
                                "[绑定] deviceId 回包解析不出标识: %.200s",
                                message.payload,
                            )
                except TimeoutError:
                    _LOGGER.warning(
                        "[绑定] 第 %s/%s 次未收到 deviceId 回包（%s 秒超时），"
                        "重连重试",
                        attempt, attempts, timeout,
                    )
                    continue
                except Exception as err:  # noqa: BLE001 - 认证已通过，不算 PIN 错
                    _LOGGER.warning(
                        "[绑定] 第 %s/%s 次 deviceinfo 握手异常: [%s] %s",
                        attempt, attempts, type(err).__name__, err,
                    )
                    continue
                # 连接被电视端提前关闭（消息流结束）也算本次失败
                _LOGGER.warning(
                    "[绑定] 第 %s/%s 次连接被提前关闭，重连重试", attempt, attempts
                )
        except Exception as err:  # noqa: BLE001
            if pin_ok:
                # PIN 已证明正确，后续重连失败只影响取 deviceId，仍可重试
                _LOGGER.warning(
                    "[绑定] 第 %s/%s 次重连失败: [%s] %s",
                    attempt, attempts, type(err).__name__, err,
                )
                continue
            _LOGGER.error(
                "[绑定] 连接 %s:%s 失败（PIN 错误或电视端服务未运行）：[%s] %s",
                host, port, type(err).__name__, err,
            )
            return False, None

    if pin_ok:
        _LOGGER.warning(
            "[绑定] %s 认证通过，但 %s 次均未回推 deviceId（固件未实现"
            " getdeviceinfo 可忽略），继续绑定",
            host, attempts,
        )
    return pin_ok, None


class TVMQTTClient:
    """管理与电视内嵌 MQTT Broker 的 TLS 加密连接.

    职责边界：
      - 只负责 MQTT 层面的连接管理（建立 / 断开 / 重发）。
      - 不持有任何 HA 状态；连接断开时通过 on_disconnected 回调通知上层。
      - 消息监听器（_listen_messages）作为后台 Task 持续运行，
        当 aiomqtt 内部迭代器因连接异常退出时，视为断连事件。

    mutual TLS 与连接参数由本模块的 build_ssl_context() / build_connect_params()
    统一提供，与绑定阶段的试连保持一致。
    """

    def __init__(
        self,
        host: str,
        port: int,
        device_id: str,
        mqtt_username: str,
        mqtt_password: str,
        on_disconnected: Callable[[], None] | None = None,
        on_message: Callable[[str, str], Awaitable[None]] | None = None,
    ) -> None:
        """初始化 MQTT 客户端.

        Args:
            host: 电视 IP 地址（用于 TCP 连接和日志）。
            port: MQTT Broker 监听端口（本项目固定 37771）。
            device_id: 设备 ID，用于格式化 Topic 与日志标识。
            mqtt_username: MQTT 认证用户名（由 PIN 码派生）。
            mqtt_password: MQTT 认证密码（由 PIN 码派生）。
            on_disconnected: 连接异常断开时的回调，在 HA 事件循环线程调用。
            on_message: 收到订阅消息时的异步回调 (topic, payload)，
                在监听器 Task 中 await；回调异常只记日志，不影响连接。
        """
        self._host = host
        self._port = port
        self._device_id = device_id  # 用于格式化 Topic
        self._mqtt_username = mqtt_username
        self._mqtt_password = mqtt_password
        self._on_disconnected = on_disconnected
        self._on_message = on_message
        # aiomqtt Client 实例，None 表示当前未连接
        self._client: Client | None = None
        # 消息监听后台 Task，用于检测断连；None 表示未启动
        self._listener_task: asyncio.Task | None = None
        # 电视端加密 deviceId：由 getdeviceinfo 请求 + data/deviceinfo 回包获得。
        # 仅用于日志与排障展示，不参与 topic 路由（新指令集所有 topic 都不含 device_id）。
        self._tv_device_id: str | None = None
        # 等待 deviceId 回包的事件，None 表示当前没有进行中的请求
        self._device_id_event: asyncio.Event | None = None

    async def connect(self) -> bool:
        """连接到电视 MQTT Broker.

        执行步骤：
          1. 停止旧监听器、销毁旧客户端（幂等，保证每次都是干净连接）。
          2. 在线程池中构建 SSLContext（避免阻塞事件循环）。
          3. 创建 aiomqtt Client 并进入异步上下文（触发 TCP + TLS + MQTT 握手）。
          4. 连接成功后订阅 callback / broadcast / apps 三条主题。
          5. 启动后台消息监听器，持续接收消息并检测断连。

        Returns:
            True 表示连接成功并已启动监听器，False 表示连接失败。
        """
        # 清理旧连接，防止重复连接时资源泄漏
        self._stop_listener()
        await self._destroy_client()

        try:
            # TLS 上下文在线程池中构建，避免 PEM 读取阻塞事件循环
            tls_context = await async_build_ssl_context()
            params = build_connect_params(
                host=self._host,
                port=self._port,
                username=self._mqtt_username,
                password=self._mqtt_password,
                tls_context=tls_context,
                # 长连接注册遗嘱：异常断连时由 Broker 代发 CLOSE
                with_will=True,
            )
            # 创建 aiomqtt Client 并手动进入异步上下文
            # __aenter__ 内部完成 TCP 连接 + TLS 握手 + MQTT CONNECT/CONNACK 交互
            self._client = Client(**params)
            await self._client.__aenter__()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Failed to connect to TV MQTT broker at %s:%s: %s",
                self._host, self._port, err,
            )
            # 连接失败时清理残留对象，确保 self._client 回到 None 状态
            await self._destroy_client()
            return False

        # ── 连接成功，执行后续初始化 ──

        # 订阅入站主题：只订阅 /hisense_home_ha/smart_box/# 一棵子树
        #   data/deviceinfo —— getdeviceinfo 的回包（本层解析后缓存，不进业务回调）
        #   data/apps     —— 应用列表回推（唯一有业务消费者的主题）
        # 用一层通配而不是两条精确 topic，是为了兼容电视端"带 device_id"的变体；
        # 该子树不包含本端下发用的 tv/homelink_cmd/*，不会收到自己发出的指令。
        # 订阅失败不影响连接本身，仅记录警告
        try:
            await self._client.subscribe((MQTT_TOPIC_UPLINK_WILDCARD, 0))
            _LOGGER.info(
                "Subscribed to %s for %s", MQTT_TOPIC_UPLINK_WILDCARD, self._device_id
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Failed to subscribe topics: %s", err)

        # 启动后台消息监听器：持续阻塞等待消息，迭代器异常退出即视为断连
        self._start_listener()

        return True

    def _start_listener(self) -> None:
        """启动消息监听器后台 Task.

        先停止旧 Task（幂等），再创建新 Task。
        使用 get_event_loop().create_task 而非 asyncio.ensure_future，
        语义更明确，且与 HA 异步模型兼容。
        """
        self._stop_listener()
        self._listener_task = asyncio.get_event_loop().create_task(self._listen_messages())
        _LOGGER.debug("Message listener started for %s", self._device_id)

    def _stop_listener(self) -> None:
        """停止消息监听器后台 Task.

        通过 cancel() 触发 CancelledError，_listen_messages 中捕获后静默退出。
        done() 检查防止对已结束的 Task 重复 cancel。
        """
        if self._listener_task and not self._listener_task.done():
            self._listener_task.cancel()
            self._listener_task = None

    async def _listen_messages(self) -> None:
        """后台消息监听协程，作为断连检测的核心机制.

        工作原理：
          aiomqtt 的 client.messages 是一个异步迭代器，只要 MQTT 连接正常，
          它会持续阻塞等待新消息。当底层 TCP 连接断开（网络故障、电视重启等），
          迭代器会抛出异常（通常是 MqttError 或 OSError），协程进入 except 分支，
          从而实现无轮询的断连检测。

        异常分类处理：
          - CancelledError：由 _stop_listener 主动取消（如重连前清理、实体卸载），
            属于正常流程，直接返回，不触发断连回调。
          - 其他 Exception：网络层或协议层异常，视为连接意外断开，
            销毁客户端并通知上层（TVRemote）更新为离线状态。

        注意：
          消息迭代器仍承担断连检测职责；收到的消息交给 on_message 回调
          （当前用于应用列表回推），回调内的异常只记日志，不触发断连。
        """
        try:
            async for message in self._client.messages:
                await self._dispatch_message(message)
        except asyncio.CancelledError:
            # 主动取消（重连前清理 / 实体卸载），不触发断连回调，直接返回
            _LOGGER.debug("Message listener cancelled for %s", self._device_id)
        except Exception as err:  # noqa: BLE001
            # 迭代器异常退出 = 连接意外断开，记录日志并通知上层
            _LOGGER.warning(
                "MQTT connection lost for %s at %s:%s: %s",
                self._device_id, self._host, self._port, err,
            )
            # 清理已失效的客户端对象，将 self._client 重置为 None
            await self._destroy_client()
            # 通知上层（TVRemote._on_mqtt_disconnected），触发离线状态更新和重连
            if self._on_disconnected:
                self._on_disconnected()

    async def _dispatch_message(self, message) -> None:
        """把单条 MQTT 消息解码后交给 on_message 回调.

        deviceId 回包由本层直接消化（只缓存 + 打日志，不进业务回调），
        其余消息（应用列表）交给 on_message。所有收到的消息都以 [MQTT←]
        前缀打 INFO 日志（截断到 _LOG_PAYLOAD_LIMIT 字符），应用列表这类大
        payload 只记录总长度，避免日志被 base64 撑爆。
        """
        topic = str(message.topic)
        payload = self._decode_payload(message.payload)
        _LOGGER.info(
            "[MQTT←] %s topic=%s len=%s payload=%s",
            self._device_id,
            topic,
            len(payload),
            _truncate_for_log(payload),
        )

        # deviceId 回包：本层消费，不进业务回调
        if self._is_device_id_topic(topic):
            self._handle_device_id(payload)
            return

        if self._on_message is None:
            return

        try:
            await self._on_message(topic, payload)
        except Exception:  # noqa: BLE001
            _LOGGER.exception(
                "[MQTT] 处理消息失败 topic=%s len=%s", topic, len(payload)
            )

    @staticmethod
    def _is_device_id_topic(topic: str) -> bool:
        """判断是否 deviceId 回包 topic（委托到模块级实现，口径只此一处）."""
        return is_device_id_topic(topic)

    def _handle_device_id(self, payload: str) -> None:
        """解析 data/deviceinfo 回包，缓存电视端加密 deviceId 并唤醒等待中的请求."""
        tv_device_id = parse_device_id_payload(payload)
        if tv_device_id is None:
            _LOGGER.warning("[MQTT] deviceId 回包解析失败: %.200s", payload)
            return

        self._tv_device_id = tv_device_id
        _LOGGER.info(
            "[MQTT] %s 电视端 deviceId=%s", self._device_id, self._tv_device_id
        )
        if self._device_id_event is not None:
            self._device_id_event.set()

    @staticmethod
    def _decode_payload(payload: object) -> str:
        """统一把 aiomqtt 的 payload（bytes/str/其他）解成 UTF-8 文本."""
        if isinstance(payload, (bytes, bytearray)):
            return bytes(payload).decode("utf-8", errors="replace")
        return "" if payload is None else str(payload)

    async def _destroy_client(self) -> None:
        """销毁 aiomqtt Client，释放底层 TCP 连接资源.

        先停止监听器（防止 _listen_messages 持有 client 引用导致 GC 延迟），
        再调用 __aexit__ 关闭 aiomqtt 内部的网络连接。
        如果 __aexit__ 本身报错（如连接已经断开），静默忽略，
        因为我们的目标是确保 self._client 最终为 None。
        """
        self._stop_listener()
        if self._client is not None:
            try:
                # 手动调用 __aexit__ 以触发 aiomqtt 内部的 DISCONNECT 发包和 socket 关闭
                await self._client.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                # 连接已断开时 __aexit__ 可能报错，静默处理，目标只是释放资源
                _LOGGER.debug("Error destroying MQTT client", exc_info=True)
            self._client = None

    async def disconnect(self) -> None:
        """主动断开与电视 MQTT Broker 的连接.

        由上层（TVRemote.async_will_remove_from_hass）在实体卸载时调用。
        先取消监听器（避免 CancelledError 触发断连回调），再销毁客户端。
        """
        self._stop_listener()
        await self._destroy_client()

    async def publish(self, topic: str, payload: str) -> None:
        """异步发布消息到电视 MQTT Broker.

        如果当前未连接（self._client is None），先尝试重连再发送。
        设计原则：
          - 发布失败只记录日志，不抛异常，调用方无需处理异常。
          - 在线 / 离线状态由消息监听器驱动，不依赖本方法的成功与否。
          - 重连逻辑仅作为 publish 路径的临时补救，正式重连由 TVRemote 的
            _async_reconnect_loop 负责，两者互不干扰。

        Args:
            topic: 目标 MQTT Topic。
            payload: 消息内容（按键名称字符串，如 "KEY_OK"）。
        """
        if self._client is None:
            # 客户端未连接，先尝试重连（可能是首次发送前连接尚未建立）
            _LOGGER.warning("MQTT client not connected, attempting reconnect")
            connected = await self.connect()
            if not connected:
                _LOGGER.error(
                    "[MQTT→] %s 发送失败: 重连 %s:%s 未成功，topic=%s payload=%s",
                    self._device_id, self._host, self._port,
                    topic, _truncate_for_log(payload),
                )
                return

        _LOGGER.info(
            "[MQTT→] %s topic=%s len=%s payload=%s",
            self._device_id,
            topic,
            len(payload),
            _truncate_for_log(payload),
        )
        try:
            # QoS=0：发出即算交付，不等 PUBACK。
            # 电视端内嵌 Broker 对 QoS 1/2 的确认握手不可靠（QoS2 曾阻塞 30s），
            # 因此发布、订阅、遗嘱统一 QoS 0；可靠性由 TCP 本身和重连机制兑现。
            # 外层超时仅防止底层 socket 写阻塞拖死调用方（如应用列表请求）。
            await asyncio.wait_for(
                self._client.publish(topic, payload, qos=0),
                timeout=MQTT_PUBLISH_TIMEOUT,
            )
        except asyncio.TimeoutError:
            _LOGGER.warning(
                "[MQTT→] %s 发送超时 (%ss) topic=%s",
                self._device_id, MQTT_PUBLISH_TIMEOUT, topic,
            )
        except Exception:  # noqa: BLE001
            # 发布失败通常意味着连接已断开，消息监听器会独立检测并触发重连
            _LOGGER.warning(
                "[MQTT→] %s 发送失败 topic=%s (连接可能已断开 %s:%s)",
                self._device_id, topic, self._host, self._port,
            )

    @property
    def connected(self) -> bool:
        """当前是否处于已连接状态.

        以 self._client 是否为 None 作为判断依据：
          - 连接建立后 self._client 被赋值。
          - 连接断开后 _destroy_client 将其重置为 None。
        """
        return self._client is not None

    @property
    def tv_device_id(self) -> str | None:
        """电视端加密 deviceId（拿到过才有值；仅用于展示与排障）."""
        return self._tv_device_id

    async def async_request_device_id(
        self,
        attempts: int = MQTT_DEVICE_ID_ATTEMPTS,
        timeout: float = MQTT_DEVICE_ID_TIMEOUT,
    ) -> str | None:
        """向电视请求加密 deviceId，成功返回该值，失败返回 None.

        与 getapps 同构：每次发一条 getdeviceinfo，等 timeout 秒，超时重试。
        拿不到只影响展示（实体属性 / 日志），不影响遥控与应用列表链路，
        因此不做降级重试风暴，单轮失败即结束，等下次重连再试。
        已有缓存值时直接返回，不再重复请求。
        """
        if self._tv_device_id:
            return self._tv_device_id
        if self._client is None:
            _LOGGER.debug("[MQTT] %s 未连接，跳过 deviceId 请求", self._device_id)
            return None

        event = asyncio.Event()
        self._device_id_event = event
        try:
            for attempt in range(1, attempts + 1):
                _LOGGER.info(
                    "[MQTT] 第 %s/%s 次请求电视端 deviceId: %s",
                    attempt, attempts, MQTT_TOPIC_GET_DEVICE_ID,
                )
                await self.publish(MQTT_TOPIC_GET_DEVICE_ID, MQTT_GET_DEVICE_ID_PAYLOAD)
                try:
                    await asyncio.wait_for(event.wait(), timeout=timeout)
                    return self._tv_device_id
                except asyncio.TimeoutError:
                    _LOGGER.warning(
                        "[MQTT] %s 在 %s 秒内未回推 deviceId",
                        self._device_id, timeout,
                    )
            return None
        finally:
            self._device_id_event = None
