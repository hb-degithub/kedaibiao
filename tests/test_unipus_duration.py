"""U校园学习时长上报（engine.io v3 over WSS）的**完全离线**测试。

约束（和适配器测试一致）：

- **不访问任何站点**：真实传输类 ``SocketDurationTransport`` 只在单测里注入
  假 socket（握手/帧收发），从不调用 ``socket.create_connection``；
- 业务会话用**虚拟时钟 + 假 transport** 跑完整时长，不产生真实 ``sleep``；
- 干跑路径用「一旦被调用就炸」的 transport 工厂，证明它**不会建连接**。

未验证项（业务帧形状、时长记账口径）不在测试里「猜对」，而是锁住：
默认不发业务帧、要发必须显式放行（``frames_verified=True``）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import unittest

from kedaibiao.platforms.unipus import duration
from kedaibiao.platforms.unipus.duration import (
    DEFAULT_PING_INTERVAL,
    DURATION_PATH,
    ENGINE_CLOSE,
    ENGINE_MESSAGE,
    ENGINE_OPEN,
    ENGINE_PING,
    ENGINE_PONG,
    KICK_CLIENT,
    KICK_PAGE_URL,
    DurationConfigError,
    DurationGateError,
    DurationProtocolError,
    DurationTransportError,
    RSetUpdate,
    SessionDurationReporter,
    SocketDurationTransport,
    apply_mask,
    build_duration_url,
    build_handshake_request,
    build_join_frame,
    build_kick_frame,
    build_kick_payload,
    decode_frame,
    decode_packet,
    encode_frame,
    encode_packet,
    expected_accept,
    parse_r_set,
    read_frame,
    redact_duration_url,
    report_duration,
)

JOIN_FRAME = "40/userActivities,"

OPEN_FRAME = '0{"sid":"test-sid","upgrades":[],"pingInterval":20000,"pingTimeout":5000}'


# --------------------------------------------------------------------------
# 假对象
# --------------------------------------------------------------------------


class VirtualClock:
    """虚拟时钟：``sleep`` 推进时间，``__call__`` 读时间。"""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class ScriptedTransport:
    """按脚本返回帧的假 transport；``TIMEOUT`` 标记模拟 recv 超时。"""

    TIMEOUT = object()

    def __init__(self, frames: list[str | object] | None = None) -> None:
        self.frames = list(frames or [])
        self.sent: list[str] = []
        self.connected_url = ""
        self.connected = False
        self.closed = False

    def connect(self, url: str) -> None:
        self.connected_url = url
        self.connected = True

    def send(self, text: str) -> None:
        self.sent.append(text)

    def recv(self) -> str:
        if not self.frames:
            raise TimeoutError("脚本里没有更多帧")
        item = self.frames.pop(0)
        if item is self.TIMEOUT:
            raise TimeoutError("模拟 recv 超时")
        assert isinstance(item, str)
        return item

    def close(self) -> None:
        self.closed = True


class ExplodingTransport:
    """一旦被用于连接就失败；用来证明干跑不建连接。"""

    def connect(self, url: str) -> None:  # pragma: no cover - 不应该被调用
        raise AssertionError("干跑不应建立连接")

    def send(self, text: str) -> None:  # pragma: no cover
        raise AssertionError("干跑不应发送")

    def recv(self) -> str:  # pragma: no cover
        raise AssertionError("干跑不应接收")

    def close(self) -> None:  # pragma: no cover
        raise AssertionError("干跑不应关闭")


class ClientSocket:
    """假 socket：记录客户端发出的字节，并用脚本回放服务端字节。"""

    def __init__(self, incoming: bytes = b"") -> None:
        self.incoming = incoming
        self.sent = b""
        self.timeout: float | None = None
        self.closed = False

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def recv(self, count: int) -> bytes:
        chunk, self.incoming = self.incoming[:count], self.incoming[count:]
        return chunk

    def settimeout(self, value: float) -> None:
        self.timeout = value

    def close(self) -> None:
        self.closed = True


class HandshakeSocket(ClientSocket):
    """收到请求后按 RFC 6455 现场算出正确的 ``Sec-WebSocket-Accept``。"""

    def __init__(self, *, status: str = "101 Switching Protocols", accept: str | None = None):
        super().__init__()
        self._status = status
        self._forced_accept = accept
        self._response = b""
        self._responded = False

    def recv(self, count: int) -> bytes:
        if not self._responded:
            request = self.sent.decode("latin-1")
            key = ""
            for line in request.split("\r\n"):
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = self._forced_accept or expected_accept(key)
            self._response = (
                f"HTTP/1.1 {self._status}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("latin-1")
            self._responded = True
            # 握手响应先于任何服务端数据帧（模拟同一 TCP 段里紧跟数据的情况）
            self.incoming = self._response + self.incoming
        return super().recv(count)


def _server_frame(opcode: int, payload: bytes = b"", *, mask_key: bytes | None = None) -> bytes:
    """构造服务端帧（默认不加掩码；传 mask_key 时加掩码，用于兼容性测试）。"""
    length = len(payload)
    header = bytearray([0x80 | opcode])
    if length < 126:
        header.append(length)
    elif length <= 0xFFFF:
        header += bytes([126]) + length.to_bytes(2, "big")
    else:
        header += bytes([127]) + length.to_bytes(8, "big")
    if mask_key is not None:
        header[1] |= 0x80
        header += mask_key
        payload = apply_mask(payload, mask_key)
    return bytes(header) + payload


# --------------------------------------------------------------------------
# engine.io v3 文本包编解码
# --------------------------------------------------------------------------


class TestEnginePacket(unittest.TestCase):
    def test_encode_ping_is_two(self) -> None:
        self.assertEqual(encode_packet(ENGINE_PING), "2")
        self.assertEqual(encode_packet(ENGINE_PONG), "3")
        self.assertEqual(encode_packet(ENGINE_OPEN, '{"sid":"x"}'), '0{"sid":"x"}')
        self.assertEqual(encode_packet(ENGINE_MESSAGE, '40["x"]'), '440["x"]')

    def test_decode_roundtrip(self) -> None:
        packet = decode_packet('0{"sid":"abc"}')
        assert packet is not None
        self.assertEqual(packet.type, ENGINE_OPEN)
        self.assertEqual(packet.data, '{"sid":"abc"}')
        self.assertEqual(decode_packet("3"), duration.EnginePacket(ENGINE_PONG, ""))

    def test_decode_rejects_empty_and_unknown(self) -> None:
        self.assertIsNone(decode_packet(""))
        self.assertIsNone(decode_packet("9"))
        self.assertIsNone(decode_packet("x"))

    def test_encode_rejects_unknown_type(self) -> None:
        with self.assertRaises(DurationConfigError):
            encode_packet("9")
        with self.assertRaises(DurationConfigError):
            encode_packet("")


# --------------------------------------------------------------------------
# RFC 6455 帧编解码
# --------------------------------------------------------------------------


class TestWebSocketFrames(unittest.TestCase):
    def test_client_frame_exact_bytes(self) -> None:
        frame = encode_frame(0x1, b"hi", mask_key=b"\x01\x02\x03\x04")
        self.assertEqual(frame, bytes([0x81, 0x82, 0x01, 0x02, 0x03, 0x04, 0x69, 0x6B]))

    def test_client_frame_uses_random_mask(self) -> None:
        first = encode_frame(0x1, b"hello")
        second = encode_frame(0x1, b"hello")
        self.assertNotEqual(first[2:6], second[2:6])
        self.assertEqual(first[0] & 0x0F, 0x1)

    def test_decode_unmasked_server_text_frame(self) -> None:
        frame = decode_frame(b"\x81\x05hello")
        assert frame is not None
        self.assertEqual((frame.opcode, frame.payload, frame.size), (0x1, b"hello", 7))

    def test_decode_masked_frame(self) -> None:
        raw = _server_frame(0x1, b"hello", mask_key=b"\xAA\xBB\xCC\xDD")
        frame = decode_frame(raw)
        assert frame is not None
        self.assertEqual(frame.opcode, 0x1)
        self.assertEqual(frame.payload, b"hello")

    def test_decode_incomplete_returns_none(self) -> None:
        self.assertIsNone(decode_frame(b""))
        self.assertIsNone(decode_frame(b"\x81"))
        self.assertIsNone(decode_frame(b"\x81\x05hel"))
        self.assertIsNone(decode_frame(b"\x81\xFE\x00"))

    def test_extended_lengths(self) -> None:
        frame_126 = encode_frame(0x1, b"x" * 200, mask_key=b"\x00\x00\x00\x00")
        self.assertEqual(frame_126[1], 0x80 | 126)
        decoded = decode_frame(_server_frame(0x1, b"x" * 200))
        assert decoded is not None
        self.assertEqual(decoded.payload, b"x" * 200)
        self.assertEqual(decoded.size, 4 + 200)

        frame_127 = decode_frame(_server_frame(0x1, b"y" * 70000))
        assert frame_127 is not None
        self.assertEqual(len(frame_127.payload), 70000)

    def test_oversized_frame_rejected(self) -> None:
        oversized = duration.MAX_FRAME_BYTES + 1
        with self.assertRaises(DurationProtocolError):
            decode_frame(b"\x81\x7F" + oversized.to_bytes(8, "big"))

    def test_fragmented_and_rsv_rejected(self) -> None:
        with self.assertRaises(DurationProtocolError):
            decode_frame(b"\x40\x00")  # RSV1 置位
        with self.assertRaises(DurationProtocolError):
            decode_frame(b"\x00\x00")  # continuation 帧（本模块不分片）

    def test_read_frame_from_socket(self) -> None:
        sock = ClientSocket(_server_frame(0x1, b"hello"))
        frame = read_frame(sock)
        self.assertEqual(frame.payload, b"hello")

    def test_read_frame_raises_on_close(self) -> None:
        sock = ClientSocket(b"")
        with self.assertRaises(DurationTransportError):
            read_frame(sock)


# --------------------------------------------------------------------------
# URL 构造、域名纪律与打码
# --------------------------------------------------------------------------


class TestDurationUrl(unittest.TestCase):
    def test_url_shape(self) -> None:
        url = build_duration_url("open-id-1", "tok-abc")
        self.assertTrue(url.startswith("wss://ucontent.unipus.cn/unipusiopoint/?"))
        self.assertIn("EIO=3", url)
        self.assertIn("transport=websocket", url)
        self.assertIn("uuid=open-id-1", url)
        self.assertIn("token=tok-abc", url)
        self.assertTrue(url.endswith("token=tok-abc"))

    def test_empty_parameters_rejected(self) -> None:
        with self.assertRaises(DurationConfigError):
            build_duration_url("", "tok")
        with self.assertRaises(DurationConfigError):
            build_duration_url("open", "")

    def test_wrong_host_rejected(self) -> None:
        with self.assertRaises(DurationProtocolError):
            duration.assert_duration_url("wss://evil.example.com/unipusiopoint/?EIO=3")
        with self.assertRaises(DurationProtocolError):
            duration.assert_duration_url("https://ucontent.unipus.cn/unipusiopoint/")
        with self.assertRaises(DurationProtocolError):
            duration.assert_duration_url("wss://ucontent.unipus.cn/other/")

    def test_token_is_redacted(self) -> None:
        url = build_duration_url("open-id-1", "SECRET-token.value")
        masked = redact_duration_url(url)
        self.assertNotIn("SECRET-token.value", masked)
        self.assertIn("token=REDACTED", masked)
        self.assertIn("uuid=open-id-1", masked)
        self.assertIn("EIO=3", masked)


# --------------------------------------------------------------------------
# HTTP Upgrade 握手
# --------------------------------------------------------------------------


class TestHandshake(unittest.TestCase):
    def test_request_shape(self) -> None:
        request = build_handshake_request(
            "ucontent.unipus.cn", 443, "/unipusiopoint/?EIO=3", "abc", origin="https://x"
        ).decode("ascii")
        self.assertTrue(request.startswith("GET /unipusiopoint/?EIO=3 HTTP/1.1\r\n"))
        self.assertIn("Host: ucontent.unipus.cn\r\n", request)
        self.assertIn("Upgrade: websocket\r\n", request)
        self.assertIn("Connection: Upgrade\r\n", request)
        self.assertIn("Sec-WebSocket-Key: abc\r\n", request)
        self.assertIn("Sec-WebSocket-Version: 13\r\n", request)
        self.assertIn("Origin: https://x\r\n", request)

    def test_no_origin_by_default(self) -> None:
        request = build_handshake_request("h", 443, "/p", "k").decode("ascii")
        self.assertNotIn("Origin:", request)

    def test_accept_computation(self) -> None:
        # RFC 6455 §1.3 的公开示例
        self.assertEqual(
            expected_accept("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
        )

    def test_transport_connect_success(self) -> None:
        sock = HandshakeSocket()
        transport = SocketDurationTransport(
            socket_factory=lambda address, timeout: sock,
            tls_wrapper=lambda raw, host, timeout: raw,
        )
        transport.connect(build_duration_url("open-id-1", "tok"))
        request = sock.sent.decode("ascii")
        self.assertTrue(request.startswith("GET /unipusiopoint/?EIO=3&transport=websocket"))
        self.assertIn("Host: ucontent.unipus.cn\r\n", request)
        self.assertEqual(sock.timeout, duration.DEFAULT_TIMEOUT)
        transport.close()
        self.assertTrue(sock.closed)

    def test_transport_rejects_non_101(self) -> None:
        sock = HandshakeSocket(status="400 Bad Request", accept="ignored")
        transport = SocketDurationTransport(
            socket_factory=lambda address, timeout: sock,
            tls_wrapper=lambda raw, host, timeout: raw,
        )
        with self.assertRaises(DurationProtocolError):
            transport.connect(build_duration_url("open-id-1", "tok"))
        self.assertTrue(sock.closed)

    def test_transport_rejects_bad_accept(self) -> None:
        sock = HandshakeSocket(accept="not-the-right-accept")
        transport = SocketDurationTransport(
            socket_factory=lambda address, timeout: sock,
            tls_wrapper=lambda raw, host, timeout: raw,
        )
        with self.assertRaises(DurationProtocolError):
            transport.connect(build_duration_url("open-id-1", "tok"))

    def test_transport_rejects_wrong_host(self) -> None:
        transport = SocketDurationTransport(
            socket_factory=lambda address, timeout: ClientSocket(),
            tls_wrapper=lambda raw, host, timeout: raw,
        )
        with self.assertRaises(DurationProtocolError):
            transport.connect("wss://evil.example.com/unipusiopoint/?EIO=3")


class TestSocketTransportFrames(unittest.TestCase):
    def _connected_transport(
        self, incoming: bytes = b""
    ) -> tuple[SocketDurationTransport, ClientSocket]:
        sock = HandshakeSocket()
        sock.incoming = incoming
        transport = SocketDurationTransport(
            socket_factory=lambda address, timeout: sock,
            tls_wrapper=lambda raw, host, timeout: raw,
        )
        transport.connect(build_duration_url("open-id-1", "tok"))
        return transport, sock

    def test_send_writes_masked_text_frame(self) -> None:
        transport, sock = self._connected_transport()
        before = len(sock.sent)
        transport.send("2")
        payload = sock.sent[before:]
        frame = decode_frame(payload)
        assert frame is not None
        self.assertEqual(frame.opcode, 0x1)
        self.assertEqual(frame.payload, b"2")
        self.assertTrue(payload[1] & 0x80)  # 客户端帧必须加掩码

    def test_recv_answers_ws_ping_with_pong(self) -> None:
        transport, sock = self._connected_transport(_server_frame(0x9, b"p"))
        # 紧随其后的文本帧
        sock.incoming += _server_frame(0x1, b"3")
        before = len(sock.sent)
        text = transport.recv()
        self.assertEqual(text, "3")
        pong = decode_frame(sock.sent[before:])
        assert pong is not None
        self.assertEqual(pong.opcode, 0xA)
        self.assertEqual(pong.payload, b"p")

    def test_recv_raises_on_close_frame(self) -> None:
        transport, _ = self._connected_transport(_server_frame(0x8))
        with self.assertRaises(DurationTransportError):
            transport.recv()


# --------------------------------------------------------------------------
# 上报器：干跑 / 闸门 / 参数校验
# --------------------------------------------------------------------------


class TestDryRun(unittest.TestCase):
    def test_dry_run_never_connects(self) -> None:
        reporter = SessionDurationReporter(
            "open-id-1", "tok", transport_factory=lambda: ExplodingTransport()
        )
        report = reporter.run(60)
        self.assertTrue(report.dry_run)
        self.assertFalse(report.connected)
        self.assertEqual(report.pings_sent, 0)
        self.assertTrue(report.ok)
        self.assertEqual(report.plan.planned_pings, 2)
        self.assertIn("token=REDACTED", report.plan.url)

    def test_plan_counts_pings_like_the_loop(self) -> None:
        reporter = SessionDurationReporter("open-id-1", "tok")
        for seconds, expected in [(5, 0), (20, 0), (25, 1), (60, 2), (61, 3), (100, 4)]:
            self.assertEqual(reporter.plan(seconds).planned_pings, expected, seconds)

    def test_dry_run_does_not_leak_token(self) -> None:
        reporter = SessionDurationReporter("open-id-1", "SECRET-token.value")
        with self.assertLogs("kedaibiao.platforms.unipus.duration", level="INFO") as logs:
            report = reporter.run(60)
        self.assertNotIn("SECRET-token.value", report.summary())
        self.assertNotIn("SECRET-token.value", "\n".join(logs.output))
        self.assertNotIn("SECRET-token.value", repr(report.plan))

    def test_plan_warns_when_kick_disabled(self) -> None:
        plan = SessionDurationReporter("open-id-1", "tok").plan(60)
        self.assertTrue(plan.join_namespace)
        self.assertFalse(plan.kick_enabled)
        self.assertTrue(any("不会真正记账" in warning for warning in plan.warnings))
        self.assertIn("不 kick", plan.mode())

    def test_plan_shows_kick_mode(self) -> None:
        reporter = SessionDurationReporter(
            "open-id-1", "tok", enable_kick=True, module="cmgt", module_group="h5"
        )
        plan = reporter.plan(60)
        self.assertTrue(plan.kick_enabled)
        self.assertIn("module=cmgt", plan.mode())
        self.assertEqual(plan.planned_pings, 2)

    def test_short_session_warns_no_ping(self) -> None:
        plan = SessionDurationReporter("open-id-1", "tok").plan(5)
        self.assertEqual(plan.planned_pings, 0)
        self.assertTrue(any("短于一个心跳周期" in warning for warning in plan.warnings))


class TestBusinessFrameGate(unittest.TestCase):
    def test_unverified_business_frames_are_refused(self) -> None:
        reporter = SessionDurationReporter(
            "open-id-1", "tok", business_frames=("40",), transport_factory=ScriptedTransport
        )
        with self.assertRaises(DurationGateError):
            reporter.run(60)
        with self.assertRaises(DurationGateError):
            reporter.run(60, confirm=True)

    def test_verified_business_frames_are_sent(self) -> None:
        clock = VirtualClock()
        transport = ScriptedTransport([OPEN_FRAME])
        reporter = SessionDurationReporter(
            "open-id-1",
            "tok",
            business_frames=("40",),
            transport_factory=lambda: transport,
            clock=clock,
            sleeper=clock.sleep,
        )
        report = reporter.run(5, confirm=True, frames_verified=True)
        self.assertEqual(transport.sent, ["40", JOIN_FRAME])
        self.assertEqual(report.business_frames_sent, ["40"])
        self.assertTrue(report.ok)
        self.assertEqual(report.plan.planned_pings, 0)


# --------------------------------------------------------------------------
# 上报器：心跳节拍与 pong 计时（虚拟时钟，零真实等待）
# --------------------------------------------------------------------------


class TestHeartbeatLoop(unittest.TestCase):
    def _run(
        self,
        frames: list[str | object],
        seconds: float,
        **kwargs: object,
    ) -> tuple[object, ScriptedTransport, VirtualClock]:
        clock = VirtualClock()
        transport = ScriptedTransport(frames)
        reporter = SessionDurationReporter(
            "open-id-1",
            "tok",
            transport_factory=lambda: transport,
            clock=clock,
            sleeper=clock.sleep,
        )
        report = reporter.run(seconds, confirm=True, **kwargs)  # type: ignore[arg-type]
        return report, transport, clock

    def test_pings_every_interval_and_counts_pongs(self) -> None:
        report, transport, clock = self._run([OPEN_FRAME, "3", "3"], 60)
        self.assertTrue(report.connected)  # type: ignore[attr-defined]
        self.assertEqual(report.pings_sent, 2)  # type: ignore[attr-defined]
        self.assertEqual(report.pongs_received, 2)  # type: ignore[attr-defined]
        self.assertEqual(report.pongs_missed, 0)  # type: ignore[attr-defined]
        self.assertEqual(report.elapsed_seconds, 60)  # type: ignore[attr-defined]
        self.assertEqual(transport.sent, [JOIN_FRAME, "2", "2"])
        self.assertTrue(transport.closed)
        self.assertEqual(report.error, "")  # type: ignore[attr-defined]

    def test_interval_is_configurable(self) -> None:
        clock = VirtualClock()
        transport = ScriptedTransport([OPEN_FRAME, "3", "3", "3"])
        reporter = SessionDurationReporter(
            "open-id-1",
            "tok",
            ping_interval=10,
            transport_factory=lambda: transport,
            clock=clock,
            sleeper=clock.sleep,
        )
        report = reporter.run(30, confirm=True)
        self.assertEqual(report.pings_sent, 2)
        self.assertEqual(report.elapsed_seconds, 30)

    def test_server_ping_gets_pong(self) -> None:
        report, transport, _ = self._run([OPEN_FRAME, "2", "3"], 25)
        self.assertEqual(report.pings_sent, 1)  # type: ignore[attr-defined]
        self.assertEqual(report.pongs_received, 1)  # type: ignore[attr-defined]
        self.assertEqual(transport.sent, [JOIN_FRAME, "2", "3"])

    def test_connection_failure_soft_lands(self) -> None:
        class Failing:
            def connect(self, url: str) -> None:
                raise OSError("connection refused")

            def send(self, text: str) -> None:  # pragma: no cover
                raise AssertionError

            def recv(self) -> str:  # pragma: no cover
                raise AssertionError

            def close(self) -> None:
                pass

        reporter = SessionDurationReporter(
            "open-id-1", "tok", transport_factory=Failing
        )
        with self.assertLogs("kedaibiao.platforms.unipus.duration", level="WARNING"):
            report = reporter.run(60, confirm=True)
        self.assertFalse(report.connected)
        self.assertFalse(report.ok)
        self.assertIn("connection refused", report.error)
        # 软着陆：不抛给调用方
        with self.assertRaises(OSError):
            reporter.run(60, confirm=True, raise_on_error=True)

    def test_bad_open_frame_is_reported(self) -> None:
        with self.assertLogs("kedaibiao.platforms.unipus.duration", level="WARNING"):
            report, _, _ = self._run(["3"], 60)
        self.assertTrue(report.connected)  # type: ignore[attr-defined]
        self.assertIn("open", report.error)  # type: ignore[attr-defined]

    def test_missing_pong_terminates_after_threshold(self) -> None:
        with self.assertLogs("kedaibiao.platforms.unipus.duration", level="WARNING"):
            report, _, _ = self._run([OPEN_FRAME, ScriptedTransport.TIMEOUT], 120)
        self.assertEqual(report.pongs_missed, 2)  # type: ignore[attr-defined]
        self.assertIn("pong", report.error)  # type: ignore[attr-defined]
        self.assertEqual(report.pongs_received, 0)  # type: ignore[attr-defined]

    def test_custom_max_missed_pongs(self) -> None:
        clock = VirtualClock()
        transport = ScriptedTransport([OPEN_FRAME, ScriptedTransport.TIMEOUT])
        reporter = SessionDurationReporter(
            "open-id-1",
            "tok",
            max_missed_pongs=1,
            transport_factory=lambda: transport,
            clock=clock,
            sleeper=clock.sleep,
        )
        with self.assertLogs("kedaibiao.platforms.unipus.duration", level="WARNING"):
            report = reporter.run(120, confirm=True)
        self.assertEqual(report.pongs_missed, 1)
        self.assertIn("pong", report.error)

    def test_received_message_frames_are_recorded(self) -> None:
        report, _, _ = self._run([OPEN_FRAME, '42["duration",{"n":1}]', "3"], 25)
        self.assertEqual(len(report.received_frames), 1)  # type: ignore[attr-defined]
        self.assertIn('42["duration"', report.received_frames[0])  # type: ignore[attr-defined]

    def test_engine_close_frame_is_reported(self) -> None:
        with self.assertLogs("kedaibiao.platforms.unipus.duration", level="WARNING"):
            report, _, _ = self._run([OPEN_FRAME, ENGINE_CLOSE], 25)
        self.assertIn("close", report.error)  # type: ignore[attr-defined]


# --------------------------------------------------------------------------
# 参数校验与便捷 API
# --------------------------------------------------------------------------


class TestValidation(unittest.TestCase):
    def test_reporter_validates_interval_and_timeout(self) -> None:
        for kwargs in (
            {"ping_interval": 0},
            {"ping_interval": -1},
            {"ping_interval": float("inf")},
            {"timeout": 0},
            {"max_missed_pongs": 0},
        ):
            with self.assertRaises(DurationConfigError):
                SessionDurationReporter("open-id-1", "tok", **kwargs)  # type: ignore[arg-type]

    def test_run_validates_seconds(self) -> None:
        reporter = SessionDurationReporter("open-id-1", "tok")
        for seconds in (0, -1, float("nan"), float("inf"), True, "60"):
            with self.assertRaises(DurationConfigError):
                reporter.run(seconds)  # type: ignore[arg-type]
        with self.assertRaises(DurationConfigError):
            reporter.run(duration.MAX_DURATION_SECONDS + 1)

    def test_report_duration_wrapper_is_dry_by_default(self) -> None:
        report = report_duration(
            "open-id-1", "tok", 60, transport_factory=lambda: ExplodingTransport()
        )
        self.assertTrue(report.dry_run)
        self.assertFalse(report.connected)
        self.assertEqual(report.plan.ping_interval, DEFAULT_PING_INTERVAL)
        self.assertTrue(report.plan.url.startswith(f"wss://ucontent.unipus.cn{DURATION_PATH}"))

    def test_report_duration_live_with_fake_transport(self) -> None:
        clock = VirtualClock()
        transport = ScriptedTransport([OPEN_FRAME, "3"])
        report = report_duration(
            "open-id-1",
            "tok",
            25,
            confirm=True,
            transport_factory=lambda: transport,
            clock=clock,
            sleeper=clock.sleep,
        )
        self.assertTrue(report.connected)
        self.assertEqual(report.pings_sent, 1)
        self.assertEqual(transport.sent, [JOIN_FRAME, "2"])

    def test_apply_mask_roundtrip(self) -> None:
        key = b"\x11\x22\x33\x44"
        data = "学习时长".encode()
        self.assertEqual(apply_mask(apply_mask(data, key), key), data)
        with self.assertRaises(DurationConfigError):
            apply_mask(b"x", b"short")

    def test_expected_accept_matches_hashlib(self) -> None:
        key = base64.b64encode(b"0123456789abcdef").decode()
        manual = base64.b64encode(
            hashlib.sha1((key + duration.WS_GUID).encode()).digest()
        ).decode()
        self.assertEqual(expected_accept(key), manual)

# --------------------------------------------------------------------------
# Socket.IO 入房 / kick（形状来自 facts §10.3；未实测，所以只锁「按事实拼帧」）
# --------------------------------------------------------------------------


class TestJoinAndKickFrames(unittest.TestCase):
    def test_join_frame_exact(self) -> None:
        self.assertEqual(build_join_frame(), "40/userActivities,")
        self.assertEqual(build_join_frame("/room"), "40/room,")
        with self.assertRaises(DurationConfigError):
            build_join_frame("userActivities")

    def test_kick_payload_fields(self) -> None:
        payload = build_kick_payload("oid", "cmgt", "h5", now_ms=1_700_000_000_000)
        self.assertEqual(
            set(payload),
            {
                "module", "moduleGroup", "client", "url", "tag1", "tag2", "tag3",
                "appId", "serviceId", "sendTimestamp", "openId", "timer",
            },
        )
        self.assertEqual(payload["client"], KICK_CLIENT)
        self.assertEqual(payload["url"], KICK_PAGE_URL)
        self.assertEqual(payload["tag1"], "cmgt")
        self.assertEqual(payload["tag2"], "h5")
        self.assertEqual(payload["appId"], 116)
        self.assertEqual(payload["serviceId"], "point")
        self.assertEqual(payload["sendTimestamp"], 1_700_000_000_000)
        self.assertEqual(payload["timer"], payload["sendTimestamp"])
        self.assertEqual(
            json.loads(str(payload["tag3"])),
            {"microBlock": "cmgt/h5", "source": "cloud", "version": "1"},
        )
        # tag3 是字符串化 JSON，键按字母序输出
        self.assertEqual(
            payload["tag3"],
            '{"microBlock":"cmgt/h5","source":"cloud","version":"1"}',
        )

    def test_kick_frame_prefix_and_json(self) -> None:
        frame = build_kick_frame("oid", "cmgt", "h5", now_ms=1_700_000_000_000)
        prefix = "42/userActivities,1"
        self.assertTrue(frame.startswith(prefix + '["kick-v2",{'))
        array = json.loads(frame[len(prefix):])
        self.assertEqual(array[0], "kick-v2")
        self.assertEqual(array[1]["openId"], "oid")
        # JSON 键按字母序（模仿参考实现的 serde_json 默认行为）
        body = frame[len(prefix):]
        self.assertLess(body.index('"appId"'), body.index('"client"'))
        self.assertLess(body.index('"client"'), body.index('"module"'))

    def test_kick_payload_validation(self) -> None:
        with self.assertRaises(DurationConfigError):
            build_kick_payload("oid", "", "h5", now_ms=1)
        with self.assertRaises(DurationConfigError):
            build_kick_payload("oid", "cmgt", "", now_ms=1)
        with self.assertRaises(DurationConfigError):
            build_kick_payload("oid", "cmgt", "h5", now_ms=0)


class TestRSetParsing(unittest.TestCase):
    def test_flat_object(self) -> None:
        update = parse_r_set('42/userActivities,{"delta":60,"msUpdate":1700}')
        self.assertEqual(update, RSetUpdate(60.0, 1700))

    def test_nested_object(self) -> None:
        update = parse_r_set('42["x",{"nested":{"delta":12.5,"msUpdate":42}}]')
        self.assertEqual(update, RSetUpdate(12.5, 42))

    def test_non_r_set_frames(self) -> None:
        self.assertIsNone(parse_r_set("3"))
        self.assertIsNone(parse_r_set("2"))
        self.assertIsNone(parse_r_set("42/userActivities,not-json"))
        self.assertIsNone(parse_r_set("42/userActivities,[1,2,3]"))
        self.assertIsNone(parse_r_set('42/userActivities,{"delta":"x","msUpdate":1}'))


class TestKickSession(unittest.TestCase):
    def _reporter(self, transport: ScriptedTransport, clock: VirtualClock, **kwargs: object):
        return SessionDurationReporter(
            "open-id-1",
            "tok",
            transport_factory=lambda: transport,
            clock=clock,
            sleeper=clock.sleep,
            wall_clock_ms=lambda: 1_700_000_000_000,
            enable_kick=True,
            module="cmgt",
            module_group="h5",
            **kwargs,  # type: ignore[arg-type]
        )

    def test_kick_sent_once_after_ack(self) -> None:
        clock = VirtualClock()
        transport = ScriptedTransport([OPEN_FRAME, "40/userActivities,", "3"])
        report = self._reporter(transport, clock).run(25, confirm=True)
        self.assertTrue(report.join_frame_sent)
        self.assertTrue(report.namespace_acked)
        self.assertTrue(report.kick_sent)
        self.assertTrue(report.ok)
        self.assertEqual(len(transport.sent), 3)
        self.assertEqual(transport.sent[0], JOIN_FRAME)
        self.assertTrue(transport.sent[1].startswith("42/userActivities,1"))
        self.assertIn('"openId":"open-id-1"', transport.sent[1])
        self.assertIn('"sendTimestamp":1700000000000', transport.sent[1])
        self.assertEqual(transport.sent[2], "2")
        self.assertEqual(
            sum(frame.startswith("42/userActivities") for frame in transport.sent), 1
        )

    def test_no_ack_skips_kick(self) -> None:
        clock = VirtualClock()
        transport = ScriptedTransport([OPEN_FRAME, "3"])
        report = self._reporter(transport, clock).run(25, confirm=True)
        self.assertTrue(report.join_frame_sent)
        self.assertFalse(report.namespace_acked)
        self.assertFalse(report.kick_sent)
        self.assertTrue(any("入房回执" in warning for warning in report.warnings))
        self.assertEqual(transport.sent, [JOIN_FRAME, "2"])
        self.assertTrue(report.ok)  # 跳 kick 是软着陆，不是错误

    def test_default_confirm_never_kicks(self) -> None:
        clock = VirtualClock()
        transport = ScriptedTransport([OPEN_FRAME, "3"])
        report = SessionDurationReporter(
            "open-id-1",
            "tok",
            transport_factory=lambda: transport,
            clock=clock,
            sleeper=clock.sleep,
        ).run(25, confirm=True)
        self.assertTrue(report.join_frame_sent)
        self.assertFalse(report.kick_sent)
        self.assertFalse(any(frame.startswith("42/userActivities") for frame in transport.sent))

    def test_join_namespace_can_be_disabled(self) -> None:
        clock = VirtualClock()
        transport = ScriptedTransport([OPEN_FRAME, "3"])
        report = SessionDurationReporter(
            "open-id-1",
            "tok",
            join_namespace=False,
            transport_factory=lambda: transport,
            clock=clock,
            sleeper=clock.sleep,
        ).run(25, confirm=True)
        self.assertFalse(report.join_frame_sent)
        self.assertEqual(transport.sent, ["2"])

    def test_kick_requires_join_and_module(self) -> None:
        with self.assertRaises(DurationConfigError):
            SessionDurationReporter("open-id-1", "tok", enable_kick=True)
        with self.assertRaises(DurationConfigError):
            SessionDurationReporter(
                "open-id-1", "tok", enable_kick=True, module="cmgt", module_group="h5",
                join_namespace=False,
            )


class TestCreditedObservation(unittest.TestCase):
    def test_r_set_delta_accumulates_and_dedupes(self) -> None:
        clock = VirtualClock()
        transport = ScriptedTransport(
            [
                OPEN_FRAME,
                '42/userActivities,{"delta":60,"msUpdate":111}',
                '42/userActivities,{"delta":60,"msUpdate":111}',  # 同一 msUpdate：去重
                "3",
            ]
        )
        reporter = SessionDurationReporter(
            "open-id-1",
            "tok",
            transport_factory=lambda: transport,
            clock=clock,
            sleeper=clock.sleep,
        )
        report = reporter.run(25, confirm=True)
        self.assertEqual(report.r_set_updates, 1)
        self.assertEqual(report.credited_seconds, 60.0)
        self.assertEqual(len(report.received_frames), 2)

    def test_credited_is_observation_only_not_stop_condition(self) -> None:
        # 记账已经达到 60s，但墙钟只跑 5s：默认仍按墙钟停，不会提前/延后
        clock = VirtualClock()
        transport = ScriptedTransport([OPEN_FRAME])
        report = SessionDurationReporter(
            "open-id-1",
            "tok",
            transport_factory=lambda: transport,
            clock=clock,
            sleeper=clock.sleep,
        ).run(5, confirm=True)
        self.assertEqual(report.elapsed_seconds, 5)
        self.assertEqual(report.credited_seconds, 0.0)


# --------------------------------------------------------------------------
# 真实任务模式（学习计时）：unipusio + start/stop（2026-12-02 实测协议）
# --------------------------------------------------------------------------
#
# 这些测试锁的是**实测事实**，不是参考实现的猜测：
#
# - ``client == "pc"``（不是 "U校园pc"）；
# - ``start`` 与 ``stop`` 都带 ``timer``（毫秒）；
# - ``tag2`` 是真实 micro（不是单元 id）；
# - 每个目标只发一次 ``start`` / 一次 ``stop``，中间靠 ping 维持；
# - ack 帧 ``43/userActivities,<id>[{"code":0,...}]`` 要能被认出来。


#: 入房回执（实测形状）
JOIN_ACK = "40/userActivities,"
#: stop 之后服务端还会补一条 ``40`` 命名空间消息；顺手验证它不会被当成 ack
BARE_40 = "40"


def _ack(index: int, *, code: int = 0, msg: str = "ok", **extra: object) -> str:
    """拼一条实测形状的 ack：``43/userActivities,<id>[{"code":0,...}]``。"""
    body = {"code": code, "msg": msg, **extra}
    return f"43/userActivities,{index}{json.dumps([body], ensure_ascii=False)}"


def _task_event(frame: str) -> object:
    """从 ``42/userActivities,<id>["start",{...}]`` 里取出事件名。"""
    return json.loads(frame[frame.index("["):])[0]


class TaskClock:
    """虚拟时钟 + 毫秒时间源（两者同步，便于断言 timer 差）。"""

    def __init__(self, epoch_ms: int = 1_700_000_000_000) -> None:
        self.now = 0.0
        self.epoch_ms = epoch_ms

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def wall_ms(self) -> int:
        return int(self.epoch_ms + self.now * 1000)


class TestTaskAck(unittest.TestCase):
    """ack 是「这条 start/stop 被接受没有」的唯一信号，必须解析得住。"""

    def test_start_ack_with_concurrent(self) -> None:
        ack = duration.parse_task_ack(
            '43/userActivities,0[{"code":0,"msg":"ok","concurrent":1}]'
        )
        assert ack is not None
        self.assertEqual(ack.index, 0)
        self.assertTrue(ack.ok)
        self.assertEqual(ack.concurrent, 1)
        self.assertEqual(ack.msg, "ok")

    def test_stop_ack(self) -> None:
        ack = duration.parse_task_ack('43/userActivities,1[{"code":0,"msg":"ok"}]')
        assert ack is not None
        self.assertEqual(ack.index, 1)
        self.assertTrue(ack.ok)

    def test_string_code_zero_is_ok(self) -> None:
        ack = duration.parse_task_ack('43/userActivities,2[{"code":"0"}]')
        assert ack is not None
        self.assertTrue(ack.ok, "平台 code 类型不稳定，字符串 0 也算接受")

    def test_nonzero_code_is_not_ok(self) -> None:
        ack = duration.parse_task_ack(
            '43/userActivities,3[{"code":100002,"msg":"没有权限"}]'
        )
        assert ack is not None
        self.assertFalse(ack.ok)
        self.assertEqual(ack.msg, "没有权限")

    def test_bool_code_is_not_ok(self) -> None:
        ack = duration.parse_task_ack('43/userActivities,0[{"code":false}]')
        assert ack is not None
        self.assertFalse(ack.ok, "False == 0 不能当成 code 0")

    def test_non_ack_frames(self) -> None:
        for frame in (
            "",
            BARE_40,
            "2",
            "3",
            JOIN_ACK,
            '42/userActivities,0["start",{"module":"g"}]',
            "43/userActivities,0[not json]",
            '43/userActivities,0"text"',
        ):
            with self.subTest(frame=frame):
                self.assertIsNone(duration.parse_task_ack(frame))

    def test_custom_namespace(self) -> None:
        self.assertIsNone(duration.parse_task_ack('43/other,0[{"code":0}]'))
        self.assertIsNotNone(
            duration.parse_task_ack('43/other,0[{"code":0}]', namespace="/other")
        )


class TestTaskModeFrames(unittest.TestCase):
    def _target(self, **overrides: object) -> duration.TaskTarget:
        payload: dict[str, object] = {
            "instance": "course-v2:abc+book+2024",
            "unit": "u1",
            "group": "u1g2",
            "micro": "m7",
            "name": "Exercise 1",
        }
        payload.update(overrides)
        return duration.TaskTarget(**payload)  # type: ignore[arg-type]

    def test_task_url_uses_unipusio_path(self) -> None:
        url = duration.build_task_duration_url("open-1", "tok")
        self.assertIn("/unipusio/", url)
        self.assertIn("EIO=3", url)
        self.assertIn("uuid=open-1", url)
        self.assertNotIn("/unipusiopoint/", url)

    def test_task_url_rejects_other_host(self) -> None:
        with self.assertRaises(duration.DurationProtocolError):
            duration.assert_task_duration_url("wss://evil.example.com/unipusio/")

    def test_page_base_shape(self) -> None:
        base = duration.build_task_page_base(
            class_id="123", curricula_id="456", course_resource_id="789"
        )
        self.assertIn("/_explorationpc_default/pc.html?", base)
        self.assertIn("cid=123", base)
        self.assertIn("cloudCurriculaId=456", base)
        self.assertIn("courseResourceId=789", base)
        self.assertIn("source=cloud", base)

    def test_page_base_without_resource_id(self) -> None:
        base = duration.build_task_page_base(class_id="1", curricula_id="2")
        self.assertNotIn("courseResourceId", base)

    def test_task_page_url_and_tag3_use_micro(self) -> None:
        target = self._target()
        url = target.page_url("https://ucontent.unipus.cn/pc.html?x=1")
        self.assertTrue(
            url.endswith("#/course-v2:abc+book+2024/courseware/u1/m7/u1g2")
        )
        self.assertEqual(
            json.loads(target.tag3()),
            {"microBlock": "u1/m7", "version": "1", "source": "ucontent"},
        )

    def test_micro_does_not_default_to_unit(self) -> None:
        target = duration.TaskTarget(instance="inst", unit="u1", group="g1")
        self.assertEqual(target.micro, "", "micro 不能悄悄回落到单元 id")
        self.assertFalse(target.ready)

    def test_micro_must_be_string(self) -> None:
        with self.assertRaises(duration.DurationConfigError):
            duration.TaskTarget(instance="i", unit="u1", group="g1", micro=7)  # type: ignore[arg-type]

    def test_join_frame_has_query_and_trailing_comma(self) -> None:
        frame = duration.build_task_join_frame("open-1", "tok")
        self.assertTrue(frame.startswith("40/userActivities?uuid=open-1"))
        self.assertIn("token=tok", frame)
        self.assertTrue(frame.endswith(","))

    def test_join_frame_redaction_keeps_shape(self) -> None:
        frame = duration.build_task_join_frame("open-1", "secret-token")
        redacted = duration.redact_task_join_frame(frame)
        self.assertIn("token=REDACTED", redacted)
        self.assertNotIn("secret-token", redacted)
        self.assertTrue(redacted.endswith(","), "末尾逗号是协议的一部分，不能丢")
        self.assertIn("uuid=open-1", redacted)

    def test_start_payload_carries_timer_pc_and_micro(self) -> None:
        payload = duration.build_task_start_payload(
            self._target(), page_base="PB", timer_ms=1_700_000_000_123
        )
        self.assertEqual(payload["module"], "u1g2")
        self.assertEqual(payload["moduleGroup"], "course-v2:abc+book+2024")
        self.assertEqual(payload["client"], "pc")
        self.assertEqual(payload["tag1"], "u1")
        self.assertEqual(payload["tag2"], "m7", "tag2 必须是真实 micro")
        self.assertEqual(payload["timer"], 1_700_000_000_123)
        self.assertEqual(json.loads(payload["tag3"])["microBlock"], "u1/m7")
        self.assertTrue(str(payload["url"]).startswith("PB#/"))

    def test_start_payload_default_client_is_literal_pc(self) -> None:
        payload = duration.build_task_start_payload(
            self._target(), page_base="PB", timer_ms=1
        )
        self.assertEqual(payload["client"], "pc")
        self.assertEqual(duration.TASK_CLIENT, "pc")

    def test_start_payload_requires_micro(self) -> None:
        target = duration.TaskTarget(instance="i", unit="u1", group="g1")
        with self.assertRaises(duration.DurationConfigError):
            duration.build_task_start_payload(target, page_base="PB", timer_ms=1)

    def test_start_payload_requires_positive_timer(self) -> None:
        for bad in (0, -5, True, 1.5, None):
            with self.subTest(timer=bad), self.assertRaises(duration.DurationConfigError):
                duration.build_task_start_payload(
                    self._target(), page_base="PB", timer_ms=bad  # type: ignore[arg-type]
                )

    def test_start_frame_exact_shape(self) -> None:
        frame = duration.build_task_start_frame(
            self._target(), page_base="PB", timer_ms=1_700_000_000_123
        )
        self.assertTrue(
            frame.startswith('42/userActivities,0["start",'),
            "实测：入房之后第一条 start 的 ack id 是 0",
        )
        event, body = json.loads(frame[frame.index("["):])
        self.assertEqual(event, "start")
        self.assertEqual(body["client"], "pc")
        self.assertEqual(body["timer"], 1_700_000_000_123)

    def test_stop_frame_exact_shape(self) -> None:
        frame = duration.build_task_stop_frame(
            self._target(), page_base="PB", timer_ms=1_700_000_000_999
        )
        self.assertTrue(
            frame.startswith('42/userActivities,1["stop",'),
            "实测：紧跟 start 的 stop ack id 是 1",
        )
        event, body = json.loads(frame[frame.index("["):])
        self.assertEqual(event, "stop")
        self.assertEqual(body["timer"], 1_700_000_000_999)
        self.assertEqual(body["tag2"], "m7")

    def test_message_id_is_configurable(self) -> None:
        frame = duration.build_task_start_frame(
            self._target(), page_base="PB", timer_ms=1, message_id=7
        )
        self.assertTrue(frame.startswith("42/userActivities,7["))
        with self.assertRaises(duration.DurationConfigError):
            duration.build_task_start_frame(
                self._target(), page_base="PB", timer_ms=1, message_id=-1
            )


class TestTaskModePlan(unittest.TestCase):
    def _target(self) -> duration.TaskTarget:
        return duration.TaskTarget(instance="inst", unit="u1", group="u1g1", micro="m1")

    def test_plan_summary_and_pings(self) -> None:
        plan = duration.plan_task_duration(
            "open-1", "tok", [self._target()], seconds=60, page_base="PB"
        )
        self.assertEqual(plan.requested_seconds, 60)
        self.assertEqual(plan.planned_pings(), 2, "60s / 20s 间隔 → 2 次 ping")
        self.assertEqual(plan.total_seconds, 60)
        self.assertIn("1 个目标", plan.summary())

    def test_two_targets_double_total(self) -> None:
        plan = duration.plan_task_duration(
            "open-1", "tok", [self._target(), self._target()], seconds=30, page_base="PB"
        )
        self.assertEqual(plan.total_seconds, 60)
        self.assertEqual(plan.planned_pings(), 2)

    def test_plan_join_frame_is_redacted(self) -> None:
        plan = duration.plan_task_duration(
            "open-1", "tok-secret", [self._target()], seconds=60, page_base="PB"
        )
        self.assertIn("REDACTED", plan.join_frame)
        self.assertNotIn("tok-secret", plan.join_frame)

    def test_empty_targets_rejected(self) -> None:
        with self.assertRaises(duration.DurationConfigError):
            duration.plan_task_duration("open-1", "tok", [], seconds=60, page_base="PB")

    def test_missing_page_base_rejected(self) -> None:
        with self.assertRaises(duration.DurationConfigError):
            duration.plan_task_duration(
                "open-1", "tok", [self._target()], seconds=60, page_base=""
            )

    def test_missing_micro_rejected(self) -> None:
        target = duration.TaskTarget(instance="inst", unit="u1", group="u1g1")
        with self.assertRaises(duration.DurationConfigError):
            duration.plan_task_duration(
                "open-1", "tok", [target], seconds=60, page_base="PB"
            )

    def test_warns_realtime_accounting(self) -> None:
        plan = duration.plan_task_duration(
            "open-1", "tok", [self._target()], seconds=30, page_base="PB"
        )
        self.assertTrue(any("1×" in warning for warning in plan.warnings))

    def test_warns_serial_total_time(self) -> None:
        plan = duration.plan_task_duration(
            "open-1", "tok", [self._target(), self._target()], seconds=60, page_base="PB"
        )
        self.assertTrue(any("逐组串行" in warning for warning in plan.warnings))


class TestTaskModeRun(unittest.TestCase):
    def _target(self, **overrides: object) -> duration.TaskTarget:
        payload: dict[str, object] = {
            "instance": "inst",
            "unit": "u1",
            "group": "u1g1",
            "micro": "m1",
        }
        payload.update(overrides)
        return duration.TaskTarget(**payload)  # type: ignore[arg-type]

    def test_dry_run_never_connects(self) -> None:
        report = duration.run_task_duration(
            "open-1", "tok", [self._target()], seconds=300, page_base="PB",
            transport_factory=ExplodingTransport,
        )
        self.assertTrue(report.dry_run)
        self.assertFalse(report.connected)
        self.assertEqual(report.starts_sent, 0)
        self.assertEqual(report.records, [])
        self.assertIn("REDACTED", report.plan.join_frame)
        self.assertIn("干跑", report.summary())
        self.assertIn("预计 ping", report.summary())

    def test_single_target_start_hold_stop(self) -> None:
        clock = TaskClock()
        transport = ScriptedTransport([OPEN_FRAME, JOIN_ACK, _ack(0), _ack(1)])
        report = duration.run_task_duration(
            "open-1", "tok", [self._target()], seconds=20, page_base="PB",
            confirm=True, transport_factory=lambda: transport,
            clock=clock, sleeper=clock.sleep, wall_clock_ms=clock.wall_ms,
        )
        self.assertTrue(report.connected)
        self.assertTrue(report.joined)
        self.assertEqual(report.starts_sent, 1)
        self.assertEqual(report.stops_sent, 1)
        self.assertEqual(report.acks_seen, 2)
        self.assertEqual(report.acks_ok, 2)
        self.assertFalse(report.error)
        self.assertTrue(transport.closed)

        frames = [frame for frame in transport.sent if frame.startswith("42/userActivities,")]
        self.assertEqual([_task_event(frame) for frame in frames], ["start", "stop"])
        # 20s < 20s 心跳间隔：期间不发 ping
        self.assertEqual(report.pings_sent, 0)
        self.assertEqual(report.timed_seconds, 20.0)

        record = report.records[0]
        self.assertEqual(record.held_seconds, 20)
        self.assertEqual(record.elapsed_seconds, 20.0)
        self.assertEqual(record.stop_timer_ms - record.start_timer_ms, 20_000)
        self.assertTrue(record.ack_ok)

    def test_start_is_sent_only_once_per_target(self) -> None:
        clock = TaskClock()
        transport = ScriptedTransport([OPEN_FRAME, JOIN_ACK, _ack(0), _ack(1)])
        duration.run_task_duration(
            "open-1", "tok", [self._target()], seconds=60, page_base="PB",
            confirm=True, transport_factory=lambda: transport,
            clock=clock, sleeper=clock.sleep, wall_clock_ms=clock.wall_ms,
        )
        starts = [f for f in transport.sent if f.startswith('42/userActivities,0["start"')]
        self.assertEqual(len(starts), 1, "SDK 只发一次 start；重发会被服务端停表")

    def test_two_targets_are_sequential(self) -> None:
        clock = TaskClock()
        transport = ScriptedTransport(
            [OPEN_FRAME, JOIN_ACK, _ack(0), _ack(1), _ack(2), _ack(3)]
        )
        targets = [
            self._target(group="u1g1", micro="m1"),
            self._target(unit="u2", group="u2g1", micro="m2", name="Unit 2"),
        ]
        report = duration.run_task_duration(
            "open-1", "tok", targets, seconds=20, page_base="PB",
            confirm=True, transport_factory=lambda: transport,
            clock=clock, sleeper=clock.sleep, wall_clock_ms=clock.wall_ms,
        )
        frames = [frame for frame in transport.sent if frame.startswith("42/userActivities,")]
        self.assertEqual(
            [_task_event(frame) for frame in frames], ["start", "stop", "start", "stop"]
        )
        self.assertTrue(frames[0].startswith("42/userActivities,0["))
        self.assertTrue(frames[1].startswith("42/userActivities,1["))
        self.assertTrue(frames[2].startswith("42/userActivities,2["))
        self.assertTrue(frames[3].startswith("42/userActivities,3["))
        self.assertEqual(
            [record.target.group for record in report.records], ["u1g1", "u2g1"]
        )
        self.assertEqual(
            [record.elapsed_seconds for record in report.records], [20.0, 20.0]
        )
        self.assertEqual(report.timed_seconds, 40.0)
        self.assertEqual(report.acks_ok, 4)

        # tag2 跟着目标走（第二个目标是 u2/m2）
        second_start = json.loads(frames[2][frames[2].index("["):])[1]
        self.assertEqual(second_start["tag2"], "m2")
        self.assertEqual(second_start["tag1"], "u2")

    def test_ping_cadence_during_hold(self) -> None:
        clock = TaskClock()
        transport = ScriptedTransport([OPEN_FRAME, JOIN_ACK, _ack(0), _ack(1)])
        report = duration.run_task_duration(
            "open-1", "tok", [self._target()], seconds=45, page_base="PB",
            confirm=True, transport_factory=lambda: transport,
            clock=clock, sleeper=clock.sleep, wall_clock_ms=clock.wall_ms,
        )
        self.assertEqual(report.pings_sent, 2, "45s 内含 20s、40s 两次 ping")
        self.assertEqual(transport.sent.count("2"), 2)
        self.assertEqual(report.records[0].held_seconds, 45)

    def test_server_ping_is_answered_with_pong(self) -> None:
        clock = TaskClock()
        transport = ScriptedTransport(
            [OPEN_FRAME, JOIN_ACK, _ack(0), "2", _ack(1)]
        )
        report = duration.run_task_duration(
            "open-1", "tok", [self._target()], seconds=20, page_base="PB",
            confirm=True, transport_factory=lambda: transport,
            clock=clock, sleeper=clock.sleep, wall_clock_ms=clock.wall_ms,
        )
        self.assertIn("3", transport.sent, "收到服务端 ping 必须回 pong")
        self.assertEqual(report.pongs_received, 0, "发 ping 收到的才是 pong")

    def test_r_set_is_observed_once(self) -> None:
        clock = TaskClock()
        r_set = '42/userActivities,["r_set",{"delta":20,"msUpdate":1000}]'
        transport = ScriptedTransport(
            [OPEN_FRAME, JOIN_ACK, _ack(0), r_set, r_set, _ack(1)]
        )
        report = duration.run_task_duration(
            "open-1", "tok", [self._target()], seconds=20, page_base="PB",
            confirm=True, transport_factory=lambda: transport,
            clock=clock, sleeper=clock.sleep, wall_clock_ms=clock.wall_ms,
        )
        self.assertEqual(report.r_set_updates, 1, "同一 msUpdate 只能记一次")
        self.assertEqual(report.credited_seconds, 20.0)

    def test_start_rejected_skips_target(self) -> None:
        clock = TaskClock()
        transport = ScriptedTransport(
            [OPEN_FRAME, JOIN_ACK, _ack(0, code=100002, msg="没有权限")]
        )
        report = duration.run_task_duration(
            "open-1", "tok", [self._target()], seconds=20, page_base="PB",
            confirm=True, transport_factory=lambda: transport,
            clock=clock, sleeper=clock.sleep, wall_clock_ms=clock.wall_ms,
        )
        self.assertEqual(report.starts_sent, 1)
        self.assertEqual(report.stops_sent, 0, "start 被拒就不该再发 stop")
        self.assertEqual(report.records[0].skipped, "start_rejected")
        self.assertTrue(any("start 被拒" in warning for warning in report.warnings))
        self.assertIn("跳过", report.records[0].describe())

    def test_missing_acks_land_softly(self) -> None:
        clock = TaskClock()
        transport = ScriptedTransport([OPEN_FRAME, JOIN_ACK])
        report = duration.run_task_duration(
            "open-1", "tok", [self._target()], seconds=10, page_base="PB",
            confirm=True, transport_factory=lambda: transport,
            clock=clock, sleeper=clock.sleep, wall_clock_ms=clock.wall_ms,
        )
        self.assertFalse(report.error)
        self.assertEqual(report.starts_sent, 1)
        self.assertEqual(report.stops_sent, 1)
        self.assertIsNone(report.records[0].start_ack)
        self.assertTrue(any("未收到 start 回执" in w for w in report.warnings))
        self.assertTrue(any("未收到 stop 回执" in w for w in report.warnings))

    def test_missing_join_ack_still_sends_start(self) -> None:
        clock = TaskClock()
        transport = ScriptedTransport([OPEN_FRAME, _ack(0), _ack(1)])
        report = duration.run_task_duration(
            "open-1", "tok", [self._target()], seconds=10, page_base="PB",
            confirm=True, transport_factory=lambda: transport,
            clock=clock, sleeper=clock.sleep, wall_clock_ms=clock.wall_ms,
        )
        self.assertFalse(report.joined)
        self.assertEqual(report.starts_sent, 1)
        self.assertTrue(any("入房回执" in w for w in report.warnings))

    def test_should_stop_finishes_current_target(self) -> None:
        clock = TaskClock()
        flag = {"stop": False}

        def sleeper(seconds: float) -> None:
            clock.sleep(seconds)
            flag["stop"] = True

        transport = ScriptedTransport(
            [OPEN_FRAME, JOIN_ACK, _ack(0), _ack(1), _ack(2), _ack(3)]
        )
        targets = [self._target(), self._target(unit="u2", group="u2g1", micro="m2")]
        report = duration.run_task_duration(
            "open-1", "tok", targets, seconds=20, page_base="PB",
            confirm=True, transport_factory=lambda: transport,
            clock=clock, sleeper=sleeper, wall_clock_ms=clock.wall_ms,
            should_stop=lambda: flag["stop"],
        )
        self.assertEqual(report.stopped, "cancelled")
        self.assertEqual(report.starts_sent, 1, "已经开始的计时必须先 stop，不能再开下一个")
        self.assertEqual(report.stops_sent, 1)
        self.assertEqual(len(report.records), 1)

    def test_connection_error_lands_softly(self) -> None:
        report = duration.run_task_duration(
            "open-1", "tok", [self._target()], seconds=60, page_base="PB",
            confirm=True, transport_factory=ExplodingTransport,
        )
        self.assertFalse(report.ok)
        self.assertTrue(report.error)
        self.assertIn("失败", report.summary())

    def test_raise_on_error(self) -> None:
        with self.assertRaises(AssertionError):
            duration.run_task_duration(
                "open-1", "tok", [self._target()], seconds=60, page_base="PB",
                confirm=True, transport_factory=ExplodingTransport,
                raise_on_error=True,
            )


# --------------------------------------------------------------------------
# 单元进度 → 真实 micro
# --------------------------------------------------------------------------


class TestUnitMicros(unittest.TestCase):
    PAYLOAD = {
        "code": 0,
        "rt": {
            "micros": {
                "u1/m1": {"duration": 60},
                "u1/m2": {"duration": None},
                "u2/m1": {"duration": 5},
            }
        },
    }

    def test_parse_filters_by_unit_prefix(self) -> None:
        self.assertEqual(duration.parse_unit_micros(self.PAYLOAD, "u1"), ["m1", "m2"])
        self.assertEqual(duration.parse_unit_micros(self.PAYLOAD, "u2"), ["m1"])

    def test_parse_unknown_unit_is_empty(self) -> None:
        self.assertEqual(duration.parse_unit_micros(self.PAYLOAD, "u9"), [])

    def test_parse_missing_or_broken(self) -> None:
        for payload in ({}, {"rt": {}}, {"rt": {"micros": []}}, {"rt": {"micros": None}}):
            with self.subTest(payload=payload):
                self.assertEqual(duration.parse_unit_micros(payload, "u1"), [])

    def test_parse_rejects_empty_unit_id(self) -> None:
        with self.assertRaises(duration.DurationConfigError):
            duration.parse_unit_micros(self.PAYLOAD, "")


class FakeUnipusClient:
    """只实现 ``request`` 的假编排器：记录调用、按脚本返回响应。"""

    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, object]] = []

    async def request(
        self,
        app: object,
        method: str,
        path: str,
        *,
        family: str,
        path_params: dict[str, object] | None = None,
        query: dict[str, object] | None = None,
        payload: dict[str, object] | None = None,
        host_headers: bool = False,
    ) -> object:
        self.calls.append(
            {
                "app": app,
                "method": method,
                "path": path,
                "family": family,
                "path_params": dict(path_params or {}),
                "query": dict(query or {}),
                "host_headers": host_headers,
            }
        )
        return self.responses.pop(0)


class TestUnitMicrosFetch(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_unit_micros_uses_unit_endpoint(self) -> None:
        client = FakeUnipusClient([TestUnitMicros.PAYLOAD])
        micros = await duration.fetch_unit_micros(client, "inst-1", "u1", "open-1")
        self.assertEqual(micros, ["m1", "m2"])
        call = client.calls[0]
        self.assertEqual(call["method"], "GET")
        self.assertEqual(
            call["path"],
            "/course/api/v2/course_progress/{course_id}/{unit_id}/{open_id}/default",
        )
        self.assertIn("{open_id}", str(call["path"]), "不能落到 3 段式或 2 段式")
        self.assertEqual(
            call["path_params"],
            {"course_id": "inst-1", "unit_id": "u1", "open_id": "open-1"},
        )
        self.assertEqual(call["family"], "ucontent")
        self.assertFalse(call["host_headers"])

    async def test_fetch_unit_micros_requires_ids(self) -> None:
        client = FakeUnipusClient([])
        for args in (("", "u1", "open"), ("inst", "", "open"), ("inst", "u1", "")):
            with self.subTest(args=args), self.assertRaises(duration.DurationConfigError):
                await duration.fetch_unit_micros(client, *args)
        self.assertEqual(client.calls, [])


# --------------------------------------------------------------------------
# 门户学习记录（逐组近实时 / 汇总滞后）
# --------------------------------------------------------------------------


STUDY_UNIT_PAYLOAD = {
    "code": 1,
    "value": {
        "list": [
            {
                "role": "unit",
                "nodeId": "u1",
                "name": "Unit 1",
                "children": [
                    {
                        "role": "micro",
                        "nodeId": "m1",
                        "list": [
                            {
                                "role": "group",
                                "nodeId": "g1",
                                "name": "阅读",
                                "duration": 61,
                                "finishProgress": 1,
                            },
                            {
                                "role": "group",
                                "nodeId": "g2",
                                "name": "听力",
                                "duration": None,
                                "finishProgress": 0,
                            },
                        ],
                    }
                ],
            }
        ]
    },
}

STUDY_TOTAL_PAYLOAD = {
    "code": 1,
    "value": {
        "totalDetail": {"duration": 3600, "finishProgress": 0.5},
        "unitList": [
            {"nodeId": "u1", "name": "Unit 1", "duration": 1200, "finishProgress": 0.2}
        ],
    },
}


class TestStudyRecordParsing(unittest.TestCase):
    def test_parse_study_unit_is_recursive(self) -> None:
        rows = duration.parse_study_unit(STUDY_UNIT_PAYLOAD)
        self.assertEqual([row["id"] for row in rows], ["g1", "g2"])
        self.assertEqual(rows[0]["name"], "阅读")
        self.assertEqual(rows[0]["duration"], 61.0)
        self.assertEqual(rows[0]["finish_progress"], 1)
        self.assertIsNone(rows[1]["duration"], "null 必须保持 None，不能当 0")

    def test_parse_study_unit_dedupes_and_ignores_other_roles(self) -> None:
        payload = {
            "value": {
                "list": [
                    {"role": "group", "nodeId": "g1", "duration": 10},
                    {"role": "group", "nodeId": "g1", "duration": 10},
                    {"role": "unit", "nodeId": "u1", "duration": 999},
                ]
            }
        }
        rows = duration.parse_study_unit(payload)
        self.assertEqual([row["id"] for row in rows], ["g1"])

    def test_parse_study_unit_empty(self) -> None:
        for payload in ({}, {"value": {}}, {"value": {"list": []}}, None, []):
            with self.subTest(payload=payload):
                self.assertEqual(duration.parse_study_unit(payload), [])

    def test_parse_study_total(self) -> None:
        total = duration.parse_study_total(STUDY_TOTAL_PAYLOAD)
        self.assertEqual(total["duration"], 3600.0)
        self.assertEqual(total["finish_progress"], 0.5)
        self.assertEqual([unit["id"] for unit in total["units"]], ["u1"])
        self.assertEqual(total["units"][0]["duration"], 1200.0)

    def test_parse_study_total_empty(self) -> None:
        total = duration.parse_study_total({})
        self.assertIsNone(total["duration"])
        self.assertIsNone(total["finish_progress"])
        self.assertEqual(total["units"], [])


class TestStudyRecordFetch(unittest.IsolatedAsyncioTestCase):
    async def test_read_study_unit_uses_portal_with_host_headers(self) -> None:
        client = FakeUnipusClient([STUDY_UNIT_PAYLOAD])
        rows = await duration.read_study_unit(client, "res-1", "u1", "app-1", "open-1")
        self.assertEqual([row["id"] for row in rows], ["g1", "g2"])
        call = client.calls[0]
        self.assertEqual(call["app"], duration.UnipusApp.PORTAL)
        self.assertEqual(call["method"], "GET")
        self.assertEqual(call["path"], "/api/tla/learningDetail/studyRecord/unitTaskSituation")
        self.assertTrue(call["host_headers"], "门户学习记录必须带宿主四头")
        self.assertEqual(
            call["query"],
            {"nodeId": "u1", "id": "res-1", "appUserId": "app-1", "ssoId": "open-1"},
        )
        self.assertEqual(call["family"], "portal")

    async def test_read_study_total_uses_trailing_slash_path(self) -> None:
        client = FakeUnipusClient([STUDY_TOTAL_PAYLOAD])
        total = await duration.read_study_total(client, "res-1", "app-1")
        self.assertEqual(total["duration"], 3600.0)
        call = client.calls[0]
        self.assertEqual(
            call["path"], "/api/tla/learningDetail/studyRecord/totalAndUnitSituation/"
        )
        self.assertTrue(call["host_headers"])
        self.assertEqual(call["query"], {"id": "res-1", "appUserId": "app-1"})

    async def test_readers_require_ids(self) -> None:
        client = FakeUnipusClient([])
        with self.assertRaises(duration.DurationConfigError):
            await duration.read_study_unit(client, "", "u1", "app-1", "open-1")
        with self.assertRaises(duration.DurationConfigError):
            await duration.read_study_unit(client, "res-1", "u1", "", "open-1")
        with self.assertRaises(duration.DurationConfigError):
            await duration.read_study_total(client, "res-1", "")
        self.assertEqual(client.calls, [])


class TestRoomPool(unittest.TestCase):
    """多房间刷时长：单房间服务端不记账（实测），所以至少 2 个房间。"""

    def test_pool_order_and_size(self) -> None:
        pool = duration.build_room_pool(6)
        self.assertEqual(len(pool), 6)
        self.assertEqual(pool[0], ("cmgt", "h5"))
        self.assertEqual(pool[5], ("tla", "h5"))

    def test_pool_clamped_to_max(self) -> None:
        pool = duration.build_room_pool(9999)
        self.assertEqual(len(pool), duration.MAX_ROOMS)

    def test_pool_rejects_zero(self) -> None:
        with self.assertRaises(duration.DurationConfigError):
            duration.build_room_pool(0)

    def test_plan_warns_single_room(self) -> None:
        plan = duration.plan_duration_pool("oid", "tok", seconds=600, rooms=1)
        self.assertTrue(any("不记账" in w for w in plan.warnings))
        self.assertEqual(len(plan.rooms), 1)

    def test_plan_estimates_ratio(self) -> None:
        plan = duration.plan_duration_pool("oid", "tok", seconds=600, rooms=6)
        self.assertAlmostEqual(plan.estimated_ratio, 4.2, places=2)
        self.assertIn("6 个房间", plan.summary())

    def test_pool_dry_run_never_connects(self) -> None:
        report = duration.run_duration_pool("oid", "tok", seconds=60, rooms=6)
        self.assertTrue(report.dry_run)
        self.assertEqual(report.credited_seconds, 0)
        self.assertEqual(report.rooms_connected, 0)

    def test_pool_aggregates_rooms(self) -> None:
        def fake_reporter(module: str, group: str):
            return duration.DurationReport(
                plan=duration.plan_duration_pool("oid", "tok", seconds=60, rooms=1),
                dry_run=False,
                connected=True,
                kick_sent=True,
                credited_seconds=100.0,
                r_set_updates=5,
            )

        report = duration.run_duration_pool(
            "oid", "tok", seconds=60, rooms=3, confirm=True, reporter=fake_reporter
        )
        self.assertEqual(report.rooms_connected, 3)
        self.assertEqual(report.rooms_kicked, 3)
        self.assertEqual(report.credited_seconds, 300.0)
        self.assertEqual(report.r_set_updates, 15)


class TestConcurrencyOption(unittest.TestCase):
    """并发数（=房间数）可调；超过安全区要提示。"""

    def test_warns_above_safe_rooms(self) -> None:
        plan = duration.plan_duration_pool("oid", "tok", seconds=600, rooms=30)
        self.assertTrue(any("安全区" in w for w in plan.warnings))
        self.assertEqual(len(plan.rooms), 30)

    def test_no_warning_within_safe_rooms(self) -> None:
        plan = duration.plan_duration_pool("oid", "tok", seconds=600, rooms=10)
        self.assertFalse(any("安全区" in w for w in plan.warnings))

    def test_concurrency_changes_estimate(self) -> None:
        low = duration.plan_duration_pool("oid", "tok", seconds=600, rooms=4)
        high = duration.plan_duration_pool("oid", "tok", seconds=600, rooms=10)
        self.assertLess(low.estimated_ratio, high.estimated_ratio)


class TestPoolProgressAndStop(unittest.TestCase):
    """刷时长池的「进度回报」与「手动停止」。

    用户 2026-11-16 报的：勾了「只刷时长」后日志停在「未勾选提交」那一行，
    10 分钟没有任何输出，以为卡死。根因是这个池子一口气阻塞 seconds 秒、
    零进度日志。下面三条锁住修复后的行为。
    """

    def test_progress_callback_fires_while_waiting(self) -> None:
        import threading
        import time as _time

        release = threading.Event()
        seen: list[tuple[float, float, int]] = []

        def slow_reporter(module: str, group: str):
            release.wait(timeout=10)
            return duration.DurationReport(
                plan=duration.plan_duration_pool("oid", "tok", seconds=60, rooms=1),
                dry_run=False, connected=True, credited_seconds=1.0,
            )

        def worker() -> None:
            duration.run_duration_pool(
                "oid", "tok", seconds=60, rooms=2, confirm=True,
                reporter=slow_reporter,
                on_progress=lambda e, t, a: seen.append((e, t, a)),
                progress_interval=1.0,
            )

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        _time.sleep(2.5)
        self.assertTrue(seen, "等待期间必须有过进度回报，否则界面看起来像卡死")
        self.assertEqual(seen[0][1], 60.0, "总量应当是目标秒数")
        release.set()
        thread.join(timeout=10)

    def test_should_stop_ends_waiting_early(self) -> None:
        import threading
        import time as _time

        release = threading.Event()
        started = _time.monotonic()

        def slow_reporter(module: str, group: str):
            release.wait(timeout=10)
            return duration.DurationReport(
                plan=duration.plan_duration_pool("oid", "tok", seconds=600, rooms=1),
                dry_run=False, connected=True,
            )

        stop = threading.Event()
        box: list[duration.DurationPoolReport] = []

        thread = threading.Thread(
            target=lambda: box.append(duration.run_duration_pool(
                "oid", "tok", seconds=600, rooms=2, confirm=True,
                reporter=slow_reporter,
                should_stop=stop.is_set,
                progress_interval=1.0,
            )),
            daemon=True,
        )
        thread.start()
        _time.sleep(1.5)
        stop.set()
        thread.join(timeout=15)
        release.set()
        self.assertTrue(box, "停止后必须返回报告，而不是一直挂着")
        self.assertEqual(box[0].stopped, "cancelled", "要标明「是被停止的」")
        self.assertLess(_time.monotonic() - started, 20, "不该等满 600 秒")

    def test_report_can_carry_stopped_reason(self) -> None:
        report = duration.DurationReport(
            plan=duration.plan_duration_pool("oid", "tok", seconds=60, rooms=1),
            dry_run=False,
        )
        self.assertEqual(report.stopped, "", "默认不是被停止的")

    def test_reporter_on_event_emits_connected_kicked_r_set(self) -> None:
        clock = VirtualClock()
        events: list[tuple[str, dict]] = []
        r_set_frame = '42/userActivities,["r_set",{"delta":35,"msUpdate":20261209}]'
        transport = ScriptedTransport([OPEN_FRAME, JOIN_FRAME, r_set_frame, "3"])
        report = report_duration(
            "oid",
            "tok",
            30,
            confirm=True,
            enable_kick=True,
            module="cmgt",
            module_group="h5",
            transport_factory=lambda: transport,
            clock=clock,
            sleeper=clock.sleep,
            wall_clock_ms=lambda: 1700000000000,
            on_event=lambda kind, payload: events.append((kind, payload)),
        )
        self.assertEqual(report.credited_seconds, 35.0)
        kinds = [k for k, _ in events]
        self.assertIn("connected", kinds)
        self.assertIn("kicked", kinds)
        self.assertIn("r_set", kinds)
        r_set_payload = dict(events)["r_set"]
        self.assertEqual(r_set_payload["delta"], 35.0)
        self.assertEqual(r_set_payload["credited"], 35.0)

    def test_pool_on_snapshot_reports_live_events_and_errors(self) -> None:
        import threading

        snapshots: list[dict] = []
        lock = threading.Lock()
        call_idx = {"n": 0}

        def make_transport():
            with lock:
                idx = call_idx["n"]
                call_idx["n"] += 1
            if idx == 1:
                # 第二个房间握手异常，确认 error 事件实时上报且不影响首个房间
                return ScriptedTransport(["bad-frame"])
            r_set_frame = '42/userActivities,["r_set",{"delta":42,"msUpdate":9901}]'
            return ScriptedTransport([OPEN_FRAME, JOIN_FRAME, r_set_frame, "3"])

        def fast_report(open_id, token, seconds, **kwargs):
            clock = VirtualClock()
            return report_duration(
                open_id,
                token,
                30,
                confirm=True,
                enable_kick=kwargs.get("enable_kick", True),
                module=kwargs.get("module", ""),
                module_group=kwargs.get("module_group", ""),
                transport_factory=make_transport,
                clock=clock,
                sleeper=clock.sleep,
                wall_clock_ms=lambda: 1700000000000,
                on_event=kwargs.get("on_event"),
            )

        from unittest import mock

        with mock.patch.object(duration, "report_duration", side_effect=fast_report):
            pool_report = duration.run_duration_pool(
                "oid",
                "tok",
                seconds=30,
                rooms=2,
                confirm=True,
                on_snapshot=lambda snap: snapshots.append(snap),
                snapshot_interval=0.5,
            )

        self.assertEqual(pool_report.rooms_connected, 2)
        self.assertEqual(pool_report.rooms_kicked, 1)
        self.assertEqual(pool_report.credited_seconds, 42.0)
        self.assertEqual(pool_report.r_set_updates, 1)
        self.assertTrue(pool_report.errors)

        events = [s["event"] for s in snapshots]
        self.assertIn("started", events)
        self.assertIn("connected", events)
        self.assertIn("kicked", events)
        self.assertIn("r_set", events)
        self.assertIn("error", events)
        r_set_snaps = [s for s in snapshots if s["event"] == "r_set"]
        self.assertEqual(r_set_snaps[-1]["credited_seconds"], 42.0)
        self.assertEqual(r_set_snaps[-1]["r_set_updates"], 1)

    def test_task_duration_on_event_emits_lifecycle_and_stop(self) -> None:
        clock = VirtualClock()
        events: list[tuple[str, dict]] = []
        target = duration.TaskTarget(
            instance="inst-1",
            unit="u1",
            group="g1",
            micro="m1",
            name="Unit 1 Listening",
        )
        ack0 = '43/userActivities,0[{"code":0,"msg":"ok","concurrent":1}]'
        ack1 = '43/userActivities,1[{"code":0,"msg":"ok"}]'
        transport = ScriptedTransport([JOIN_FRAME, ack0, "3", ack1])
        report = duration.run_task_duration(
            "oid",
            "tok",
            [target],
            seconds=40,
            page_base="https://ucontent.unipus.cn/_explorationpc_default/pc.html?cid=1&cloudCurriculaId=2&courseResourceId=3",
            confirm=True,
            transport_factory=lambda: transport,
            clock=clock,
            sleeper=clock.sleep,
            wall_clock_ms=lambda: int(1700000000000 + clock.now * 1000),
            on_event=lambda kind, payload: events.append((kind, payload)),
            tick_interval=2.0,
        )
        self.assertTrue(report.joined)
        self.assertEqual(report.starts_sent, 1)
        self.assertEqual(report.stops_sent, 1)
        kinds = [k for k, _ in events]
        self.assertIn("joined", kinds)
        self.assertIn("target_start", kinds)
        self.assertIn("target_stop", kinds)
        stop_ev = [p for k, p in events if k == "target_stop"][-1]
        self.assertTrue(stop_ev["ok"])
        self.assertEqual(stop_ev["completed_targets"], 1)
        self.assertGreaterEqual(stop_ev["cumulative_timed_seconds"], 39.0)


if __name__ == "__main__":
    unittest.main()
