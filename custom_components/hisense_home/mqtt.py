"""MQTT 协议层：TLS 上下文、连接参数、试连校验与长连接客户端.

本模块是集成中唯一直接使用 aiomqtt 的地方，向上只暴露三类入口：
  - async_test_connection()：绑定阶段用 PIN 派生的凭据试连，校验 PIN 是否正确。
  - TVMQTTClient：实体运行时持有的长连接，负责订阅与断连检测。
  - build_connect_params()：连接参数契约（协议版本、keepalive、超时、遗嘱），
    试连与长连接共用同一份，避免两处手写参数后各自漂移。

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
import logging
import ssl
from pathlib import Path
from typing import Awaitable, Callable

from aiomqtt import Client, ProtocolVersion, Will

from .const import (
    MQTT_CONNECT_TIMEOUT,
    MQTT_KEEPALIVE,
    MQTT_LASTWILL_PAYLOAD,
    MQTT_LASTWILL_QOS,
    MQTT_PORT,
    MQTT_PUBLISH_TIMEOUT,
    MQTT_TLS_CA_FILENAME,
    MQTT_TLS_CERT_FILENAME,
    MQTT_TLS_KEY_FILENAME,
    MQTT_TOPIC_APPS_WILDCARD,
    MQTT_TOPIC_BROADCAST,
    MQTT_TOPIC_CALLBACK,
    MQTT_TOPIC_LASTWILL,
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
    device_id: str | None = None,
) -> dict:
    """构建传给 aiomqtt Client 的连接参数字典（试连与长连接共用）.

    协议版本固定为 MQTT 3.1（ProtocolVersion.V31），与电视侧 Broker 保持一致。

    遗嘱：传入 device_id 时在 CONNECT 报文里寄存遗嘱 CLOSE，仅在 HA 异常
    断连（TCP 断开 / keepalive 超时）时由 Broker 代发；正常断开走
    DISCONNECT，按 MQTT 规范 Broker 不发遗嘱。试连（绑定校验 PIN）不传
    device_id，因此不带遗嘱。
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
    if device_id:
        # 遗嘱 topic 与 sendkey 同前缀，按设备 id 拼出
        params["will"] = Will(
            topic=MQTT_TOPIC_LASTWILL.format(device_id=device_id),
            payload=MQTT_LASTWILL_PAYLOAD,
            qos=MQTT_LASTWILL_QOS,
        )
    return params


async def async_test_connection(
    host: str, username: str, password: str, port: int = MQTT_PORT
) -> bool:
    """用 PIN 派生的凭据试连一次电视 Broker，连接成功即关闭.

    绑定流程专用：只验证"这套凭据能连上"，因此不订阅、不注册遗嘱。
    port 默认取 37771，电视端广播了动态端口时由调用方传入 mDNS TXT port。
    """
    # 预检查证书文件是否存在：把"证书没随集成部署"与"PIN 错误"区分开
    missing = missing_cert_files()
    for path in missing:
        _LOGGER.error("TLS cert file missing: %s", path)
    if missing:
        return False

    _LOGGER.debug(
        "Testing MQTT+TLS to %s:%s user=%s ca=%s cert=%s key=%s",
        host, port, username, CA_PATH, CLIENT_CERT_PATH, CLIENT_KEY_PATH,
    )

    try:
        tls_context = await async_build_ssl_context()
        params = build_connect_params(
            host=host,
            port=port,
            username=username,
            password=password,
            tls_context=tls_context,
        )
        async with Client(**params):
            pass  # 连接成功即关闭
        _LOGGER.info("MQTT+TLS connection to %s succeeded", host)
        return True
    except Exception as err:  # noqa: BLE001
        _LOGGER.error(
            "MQTT connection test failed for %s: [%s] %s",
            host, type(err).__name__, err,
        )
        return False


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
                device_id=self._device_id,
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

        # 订阅三条入站主题：
        #   callback  / remoteapp/mobile/{device_id}/#   —— 本机全部子主题（仅打日志）
        #   broadcast / remoteapp/mobile/broadcast/#     —— 广播子树（仅打日志）
        #   apps      通配符，既命中契约 topic /remoteapp/mobile/homelink/apps，
        #             也兼容带 device_id 的变体，是唯一有业务消费者的主题
        # 订阅失败不影响连接本身，仅记录警告
        try:
            callback_topic = MQTT_TOPIC_CALLBACK.format(device_id=self._device_id)
            broadcast_topic = MQTT_TOPIC_BROADCAST.format(device_id=self._device_id)
            await self._client.subscribe((callback_topic, 0))
            await self._client.subscribe((broadcast_topic, 0))
            await self._client.subscribe((MQTT_TOPIC_APPS_WILDCARD, 0))
            _LOGGER.info(
                "Subscribed to callback, broadcast and apps topics for %s",
                self._device_id,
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

        未注入回调时直接返回（保持旧行为：只靠迭代器阻塞检测断连）。
        所有收到的消息都以 [MQTT←] 前缀打 INFO 日志（截断到 _LOG_PAYLOAD_LIMIT
        字符），应用列表这类大 payload 只记录总长度，避免日志被 base64 撑爆。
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
        if self._on_message is None:
            return

        try:
            await self._on_message(topic, payload)
        except Exception:  # noqa: BLE001
            _LOGGER.exception(
                "[MQTT] 处理消息失败 topic=%s len=%s", topic, len(payload)
            )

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
