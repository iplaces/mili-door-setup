#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
AC 网关主程序（MQTT ↔ UDP 控制，RTP → RTSP 转发）。

主要职责：
  - 订阅 MQTT 命令（`unlock/video/audio/exit/answer/hangup`）
  - 向门禁设备发送相应的 UDP/14301 控制帧
  - 监听 UDP/14301 上的"来电"邀请并自动应答"已连接"
  - 一次管理一个活动呼叫会话（响铃 → 接听 → 结束）
  - 在同一进程内启动轻量级 RTSP 转发服务器（视频/音频）
  - 可选的本地 I/O：来电时播放门铃 WAV；GPIO 按钮自动开锁
"""

from __future__ import annotations

import binascii
from collections import deque
import json
import os
import random
import select
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

try:
    import paho.mqtt.client as mqtt
except Exception as e:  # pragma: no cover
    raise SystemExit(f"Missing dependency: paho-mqtt ({e}). Install it first.")

from local_io import BellConfig, BellPlayer, ButtonConfig, ButtonMonitor
from protocol import (
    CallInvite,
    CtrlPacket,
    build_answer_action,
    build_answer_heartbeat,
    build_connected_ack,
    build_hangup,
    build_idle_audio,
    build_idle_exit,
    build_idle_video,
    build_idle_video_heartbeat,
    build_management_heartbeat,
    build_unlock,
    parse_call_invite,
    parse_ctrl_packet,
)
from rtsp_inproc import InProcRtspServers


UDP_PORT = 14301
VIDEO_UDP_PORT = 31410
AUDIO_UDP_PORT = 31420
VIDEO_RTP_PAYLOAD = 98
VIDEO_RTP_CLOCK_RATE = 90000

DEFAULT_TOPIC_PREFIX = ""
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")


def _id_type_from_hex(name: str, value: str) -> bytes:
    value = str(value or "").strip().replace(" ", "")
    if not value:
        return b""
    try:
        raw = binascii.unhexlify(value)
    except binascii.Error as e:
        raise SystemExit(f"Invalid {name}: must be hex ({e})")
    if len(raw) != 5:
        raise SystemExit(f"Invalid {name}: expected 5 bytes / 10 hex chars, got {len(raw)} bytes")
    return raw


def _blob_from_hex(name: str, value: str) -> bytes:
    value = str(value or "").strip().replace(" ", "")
    if not value:
        return b""
    try:
        return binascii.unhexlify(value)
    except binascii.Error as e:
        raise SystemExit(f"Invalid {name}: must be hex ({e})")


def _load_json_config(path: str = CONFIG_PATH) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        raise SystemExit(f"Missing config file: {path}")
    except json.JSONDecodeError as e:
        raise SystemExit(f"Invalid config file {path}: {e}")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _log(msg: str) -> None:
    print(f"[{_now()}] {msg}", flush=True)


def _detect_local_ip(target_ip: str) -> str:
    # UDP connect 在不发送数据的情况下选择到达目标的本地地址。
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target_ip, 9))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        try:
            s.close()
        except Exception:
            pass


def _default_bell_wav() -> str:
    """
    从程序目录或其上一级目录查找门铃 WAV 文件。
    """
    base = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(base, "门铃.wav"),
        os.path.join(base, "..", "门铃.wav"),
    ]
    for p in candidates:
        ap = os.path.abspath(p)
        if os.path.exists(ap):
            return ap
    # BellPlayer 会在文件缺失时禁用门铃功能。
    return os.path.abspath(candidates[0])


@dataclass
class Config:
    """
    运行时配置。默认从同目录 `config.json` 读取。
    """

    mqtt_host: str = ""
    mqtt_port: int = 1883
    mqtt_username: str = ""
    mqtt_password: str = ""
    topic_prefix: str = ""

    # MQTT 主题：
    # - 命令：<prefix>/<id>  负载：unlock/video/audio/exit/answer/hangup
    # - 事件：<prefix>/<id>/event 负载：JSON
    event_suffix: str = "event"
    mqtt_incoming_call_repeat_s: float = 1

    udp_port: int = UDP_PORT
    video_udp_port: int = VIDEO_UDP_PORT
    audio_udp_port: int = AUDIO_UDP_PORT
    audio_uplink_input_port: int = AUDIO_UDP_PORT + 101
    video_rtp_payload: int = VIDEO_RTP_PAYLOAD
    video_rtp_clock_rate: int = VIDEO_RTP_CLOCK_RATE

    rtsp_host: str = ""
    rtsp_video_port: int = 8554
    rtsp_audio_port: int = 8555
    rtsp_audio_udp_port: int = AUDIO_UDP_PORT + 100
    rtsp_video_mount: str = "/video"
    rtsp_audio_mount: str = "/audio"

    ring_wav: str = field(default_factory=_default_bell_wav)
    ring_device: str = "hw:0,0"

    button_enabled: bool = True
    button_pin: int = 2
    button_pressed_level: int = 0

    # 呼叫行为
    ringing_timeout_s: float = 45
    active_timeout_s: float = 20
    unlock_auto_close_s: float = 5

    # 室内机在线注册用于维持门禁端的可呼叫状态。
    management_heartbeat_enabled: bool = False
    management_heartbeat_host: str = ""
    management_heartbeat_port: int = UDP_PORT
    management_heartbeat_interval_s: float = 30
    management_id_type: bytes = b""
    management_heartbeat_payload_tail: bytes = b""

    # 门禁 IP 映射：1=单元门，2=B1，3=B2。
    # door_ip_by_id 是默认出站目标；door_ips_by_id 包含来电识别用的所有 IP。
    door_ip_by_id: dict[str, str] = field(default_factory=lambda: {
        "1": "",
        "2": "",
        "3": "",
    })
    door_ips_by_id: dict[str, list[str]] = field(default_factory=dict)
    indoor_id_type: bytes = b""
    indoor_id_type_by_door_id: dict[str, bytes] = field(default_factory=dict)
    door_id_type_by_id: dict[str, bytes] = field(default_factory=lambda: {
        "1": b"",
        "2": b"",
        "3": b"",
    })

    @classmethod
    def load(cls, path: str = CONFIG_PATH) -> "Config":
        data = _load_json_config(path)
        mqtt_cfg = data.get("mqtt", {})
        udp_cfg = data.get("udp", {})
        rtp_cfg = data.get("rtp", {})
        rtsp_cfg = data.get("rtsp", {})
        bell_cfg = data.get("bell", {})
        button_cfg = data.get("button", {})
        timeout_cfg = data.get("timeouts", {})
        doors_cfg = data.get("doors", {})
        management_cfg = data.get("management", {})

        cfg = cls(
            mqtt_host=str(mqtt_cfg.get("host", "")),
            mqtt_port=int(mqtt_cfg.get("port", 1883)),
            mqtt_username=str(mqtt_cfg.get("username", "")),
            mqtt_password=str(mqtt_cfg.get("password", "")),
            topic_prefix=str(mqtt_cfg.get("topic_prefix", "")),
            event_suffix=str(mqtt_cfg.get("event_suffix", "event")),
            mqtt_incoming_call_repeat_s=float(mqtt_cfg.get("incoming_call_repeat_s", 1)),
            udp_port=int(udp_cfg.get("control_port", UDP_PORT)),
            video_udp_port=int(udp_cfg.get("video_port", VIDEO_UDP_PORT)),
            audio_udp_port=int(udp_cfg.get("audio_port", AUDIO_UDP_PORT)),
            audio_uplink_input_port=int(udp_cfg.get("audio_uplink_input_port", AUDIO_UDP_PORT + 101)),
            video_rtp_payload=int(rtp_cfg.get("video_payload", VIDEO_RTP_PAYLOAD)),
            video_rtp_clock_rate=int(rtp_cfg.get("video_clock_rate", VIDEO_RTP_CLOCK_RATE)),
            rtsp_host=str(rtsp_cfg.get("host", "")),
            rtsp_video_port=int(rtsp_cfg.get("video_port", 8554)),
            rtsp_audio_port=int(rtsp_cfg.get("audio_port", 8555)),
            rtsp_audio_udp_port=int(rtsp_cfg.get("audio_udp_port", int(udp_cfg.get("audio_port", AUDIO_UDP_PORT)) + 100)),
            rtsp_video_mount=str(rtsp_cfg.get("video_mount", "/video")),
            rtsp_audio_mount=str(rtsp_cfg.get("audio_mount", "/audio")),
            ring_wav=str(bell_cfg.get("wav_path") or _default_bell_wav()),
            ring_device=str(bell_cfg.get("device", "hw:0,0")),
            button_enabled=bool(button_cfg.get("enabled", True)),
            button_pin=int(button_cfg.get("read_pin", 2)),
            button_pressed_level=int(button_cfg.get("pressed_level", 0)),
            ringing_timeout_s=float(timeout_cfg.get("ringing_s", 45)),
            active_timeout_s=float(timeout_cfg.get("active_s", 20)),
            unlock_auto_close_s=float(timeout_cfg.get("unlock_auto_close_s", 5)),
            management_heartbeat_enabled=bool(management_cfg.get("enabled", False)),
            management_heartbeat_host=str(management_cfg.get("host", "")),
            management_heartbeat_port=int(management_cfg.get("port", UDP_PORT)),
            management_heartbeat_interval_s=float(management_cfg.get("heartbeat_interval_s", 30)),
            management_id_type=_id_type_from_hex(
                "management.id_type",
                management_cfg.get("id_type", ""),
            ),
            management_heartbeat_payload_tail=_blob_from_hex(
                "management.payload_tail_hex",
                management_cfg.get("payload_tail_hex", ""),
            ),
            indoor_id_type=_id_type_from_hex("indoor_id_type", data.get("indoor_id_type", "")),
            door_ip_by_id={},
            door_ips_by_id={},
            indoor_id_type_by_door_id={},
            door_id_type_by_id={},
        )

        door_defaults = {
            "1": ("", ""),
            "2": ("", ""),
            "3": ("", ""),
        }
        door_ids = list(door_defaults)
        for configured_door_id in doors_cfg:
            if configured_door_id not in door_ids:
                door_ids.append(str(configured_door_id))

        for door_id in door_ids:
            door_cfg = doors_cfg.get(door_id, {})
            default_ip, default_id = door_defaults.get(door_id, ("", ""))
            primary_ip = str(door_cfg.get("ip", default_ip) or "").strip()
            cfg.door_ip_by_id[door_id] = primary_ip
            door_ips: list[str] = []
            if primary_ip:
                door_ips.append(primary_ip)

            aliases = door_cfg.get("ip_aliases", [])
            if isinstance(aliases, str):
                aliases = [aliases]
            if isinstance(aliases, list):
                for alias in aliases:
                    if isinstance(alias, dict):
                        alias_ip = str(alias.get("ip", "") or "").strip()
                    else:
                        alias_ip = str(alias or "").strip()
                    if alias_ip and alias_ip not in door_ips:
                        door_ips.append(alias_ip)
            cfg.door_ips_by_id[door_id] = door_ips

            cfg.door_id_type_by_id[door_id] = _id_type_from_hex(
                f"doors.{door_id}.id_type",
                door_cfg.get("id_type", default_id),
            )
            door_indoor_id = str(door_cfg.get("indoor_id_type", "") or "").strip()
            if door_indoor_id:
                cfg.indoor_id_type_by_door_id[door_id] = _id_type_from_hex(
                    f"doors.{door_id}.indoor_id_type",
                    door_indoor_id,
                )

        if not cfg.mqtt_host:
            raise SystemExit("config.json mqtt.host is required")
        if not cfg.topic_prefix:
            raise SystemExit("config.json mqtt.topic_prefix is required")
        if cfg.management_heartbeat_enabled:
            if not cfg.management_heartbeat_host:
                raise SystemExit("config.json management.host is required when management is enabled")
            if len(cfg.management_id_type) != 5 or not cfg.management_heartbeat_payload_tail:
                raise SystemExit(
                    "management heartbeat requires a learned id_type and payload_tail_hex"
                )
        return cfg

    @property
    def cmd_subscribe_topic(self) -> str:
        # 仅单级通配符；避免接收我们自己的 `<id>/event` 发布
        return f"{self.topic_prefix}/+"

    def event_topic(self, door_id: str) -> str:
        return f"{self.topic_prefix}/{door_id}/{self.event_suffix}"

    @property
    def media_state_topic(self) -> str:
        return f"{self.topic_prefix}/media/state"


class RtspManager:
    def __init__(self, config: Config):
        self._cfg = config
        self._inproc = InProcRtspServers(
            video_rtsp_port=self._cfg.rtsp_video_port,
            video_mount=self._cfg.rtsp_video_mount,
            video_udp_port=self._cfg.video_udp_port,
            video_payload=self._cfg.video_rtp_payload,
            video_clock_rate=self._cfg.video_rtp_clock_rate,
            audio_rtsp_port=self._cfg.rtsp_audio_port,
            audio_mount=self._cfg.rtsp_audio_mount,
            audio_udp_port=self._cfg.rtsp_audio_udp_port,
            log=_log,
        )

    def ensure_video(self) -> None:
        self._inproc.ensure_video()

    def ensure_audio(self) -> None:
        self._inproc.ensure_audio()

    def stop(self) -> None:
        self._inproc.stop()


@dataclass
class CallSession:
    door_id: str
    door_ip: str
    invite: CallInvite
    state: str = "ringing"  # 响铃|接听

    created_ts: float = field(default_factory=time.monotonic)
    last_seen_ts: float = field(default_factory=time.monotonic)
    last_incoming_call_event_ts: float = 0.0

    replied_invite_msg_ids: set[int] = field(default_factory=set)
    tx_msg_id: int = 4  # b1/b3/a0/b2 序列的出站 msg_id

    heartbeat_stop: threading.Event = field(default_factory=threading.Event)
    heartbeat_thread: Optional[threading.Thread] = None


class Gateway:
    def __init__(self, config: Config):
        self._cfg = config
        self._rtsp = RtspManager(config)

        self._stop_event = threading.Event()
        self._udp_thread: Optional[threading.Thread] = None
        self._watchdog_thread: Optional[threading.Thread] = None
        self._management_heartbeat_thread: Optional[threading.Thread] = None

        self._session_lock = threading.Lock()
        self._session: Optional[CallSession] = None
        # 空闲媒体状态（视频/音频）。用于避免多个门禁同时向同一 RTP 端口推流
        # （31410/31420），导致 APP 端“同时播放两路/花屏/混音”。
        #
        # - _idle_open_doors: 最近通过 MQTT 打开的空闲媒体 door_id（video/audio）
        # - _idle_video_hb: 空闲视频保活线程（按 door_id）
        self._idle_open_doors: set[str] = set()
        self._idle_video_hb: dict[str, tuple[threading.Event, threading.Thread]] = {}
        self._audio_uplink: dict[str, tuple[threading.Event, threading.Thread]] = {}
        self._udp_drains: dict[str, tuple[threading.Event, threading.Thread]] = {}
        self._unlock_auto_close_tokens: dict[str, int] = {}
        self._media_state: dict[str, Any] = {"state": "off", "door_id": "", "door_ip": "", "mode": "off"}
        self._idle_tx_msg_id = 1
        self._management_tx_msg_id = 1

        self._udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._udp_sock.bind(("0.0.0.0", self._cfg.udp_port))
        self._udp_sock.settimeout(0.5)
        self._udp_send_lock = threading.Lock()

        # 本地 I/O 是可选的（门铃 + 按钮）。如果缺少依赖项
        # （无 `aplay`/`gpio`、缺少 WAV 等），辅助函数会记录日志并禁用
        self._bell = BellPlayer(BellConfig(wav_path=self._cfg.ring_wav, device=self._cfg.ring_device), log=_log)
        self._button = ButtonMonitor(
            ButtonConfig(pin=self._cfg.button_pin, pressed_level=self._cfg.button_pressed_level),
            on_pressed=self._on_button_pressed,
            enabled_predicate=self._button_enabled,
            log=_log,
        )

        self._mqtt = mqtt.Client()
        self._mqtt.on_connect = self._on_mqtt_connect
        self._mqtt.on_message = self._on_mqtt_message

        # 为来电映射 ip -> id；同一个门可能有多个门口机 IP。
        self._id_by_ip: dict[str, str] = {}
        for door_id, ips in self._cfg.door_ips_by_id.items():
            for ip in ips:
                if ip:
                    self._id_by_ip.setdefault(ip, door_id)

    def _next_idle_msg_id(self) -> int:
        with self._session_lock:
            msg_id = self._idle_tx_msg_id
            self._idle_tx_msg_id += 1
            if self._idle_tx_msg_id > 0xFFFFFFFF:
                self._idle_tx_msg_id = 1
            return msg_id

    def _rtsp_host_for(self, door_ip: str) -> str:
        return self._cfg.rtsp_host or _detect_local_ip(door_ip)

    def _target_id_type(self, door_id: str) -> Optional[bytes]:
        target_id_type = self._cfg.door_id_type_by_id.get(door_id, b"")
        if len(self._cfg.indoor_id_type) != 5 or len(target_id_type) != 5:
            _log(f"[UDP] missing device id mapping for door_id={door_id}")
            return None
        return target_id_type

    def _indoor_id_type(self, door_id: str) -> bytes:
        return self._cfg.indoor_id_type_by_door_id.get(door_id, self._cfg.indoor_id_type)

    def _make_idle_unlock_invite(self, *, door_id: str, door_ip: str, msg_id: int) -> Optional[CallInvite]:
        target_id_type = self._target_id_type(door_id)
        if target_id_type is None:
            return None

        raw_packet = CtrlPacket(
            src_ip=door_ip,
            src_port=self._cfg.udp_port,
            msg_id=msg_id,
            kind=0x33,
            body_len=0,
            body=b"",
            raw=b"",
        )
        return CallInvite(
            door_ip=door_ip,
            door_id_type=self._indoor_id_type(door_id),
            user_id_type=target_id_type,
            session_id=b"\x00\x00\x00\x00",
            invite_msg_id=msg_id,
            raw_packet=raw_packet,
        )

    # --- 生命周期

    def start(self) -> None:
        _log(f"[UDP] listen 0.0.0.0:{self._cfg.udp_port} (tx also uses this source port)")
        if self._cfg.button_enabled:
            self._button.start()
        else:
            _log("[GPIO] button monitor disabled")

        # 两个后台线程：
        # - UDPWorker：解析门禁控制帧 + 呼叫邀请
        # - Watchdog：强制执行响铃/活动超时
        self._udp_thread = threading.Thread(target=self._udp_worker, name="UDPWorker", daemon=True)
        self._udp_thread.start()

        self._watchdog_thread = threading.Thread(target=self._watchdog_worker, name="Watchdog", daemon=True)
        self._watchdog_thread.start()

        if self._cfg.management_heartbeat_enabled:
            self._management_heartbeat_thread = threading.Thread(
                target=self._management_heartbeat_worker,
                name="ManagementHeartbeat",
                daemon=True,
            )
            self._management_heartbeat_thread.start()
            _log(
                "[MGMT] heartbeat enabled "
                f"{self._cfg.management_heartbeat_host}:{self._cfg.management_heartbeat_port} "
                f"every {self._cfg.management_heartbeat_interval_s:g}s"
            )

        _log(f"[MQTT] connecting {self._cfg.mqtt_host}:{self._cfg.mqtt_port} ...")
        if self._cfg.mqtt_username:
            self._mqtt.username_pw_set(self._cfg.mqtt_username, self._cfg.mqtt_password or None)
        self._mqtt.connect(self._cfg.mqtt_host, self._cfg.mqtt_port, keepalive=30)
        self._mqtt.loop_start()

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self._rtsp.stop()
        except Exception:
            pass
        self._stop_audio_uplinks()
        self._stop_udp_drains()
        try:
            self._mqtt.loop_stop()
        except Exception:
            pass
        try:
            self._mqtt.disconnect()
        except Exception:
            pass
        try:
            self._udp_sock.close()
        except Exception:
            pass

    # --- MQTT

    def _on_mqtt_connect(self, client: mqtt.Client, _userdata, _flags, rc, *args) -> None:
        _log(f"[MQTT] connected rc={rc}; subscribe {self._cfg.cmd_subscribe_topic}")
        client.subscribe(self._cfg.cmd_subscribe_topic)
        self._publish_media_state("off")

    def _publish_event(self, door_id: str, event_type: str, **fields: Any) -> None:
        payload = {
            "type": event_type,
            "ts": _now(),
            **fields,
        }
        topic = self._cfg.event_topic(door_id)
        try:
            self._mqtt.publish(topic, json.dumps(payload, ensure_ascii=False))
        except Exception as e:
            _log(f"[MQTT] publish failed: {e}")

    def _publish_media_state(self, state: str, *, door_id: str = "", door_ip: str = "", mode: str = "") -> None:
        payload = {
            "state": state,
            "mode": mode or state,
            "door_id": door_id,
            "door_ip": door_ip,
            "ts": _now(),
        }
        with self._session_lock:
            self._media_state = payload
        try:
            self._mqtt.publish(self._cfg.media_state_topic, json.dumps(payload, ensure_ascii=False), retain=True)
        except Exception as e:
            _log(f"[MQTT] publish media state failed: {e}")

    def _on_mqtt_message(self, _client: mqtt.Client, _userdata, msg) -> None:
        topic = msg.topic or ""
        parts = topic.split("/")
        if len(parts) != 3:
            return
        # 主题：<prefix>/<id>
        door_id = parts[-1].strip()
        if not door_id:
            return

        raw = (msg.payload or b"").decode(errors="ignore").strip()
        if not raw:
            return

        cmd = raw
        door_ip_override = ""
        if raw.startswith("{"):
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict) and "cmd" in obj:
                    cmd = str(obj["cmd"])
                    door_ip_override = str(obj.get("door_ip", "") or "").strip()
            except Exception:
                cmd = raw

        self._handle_cmd(door_id, cmd.strip().lower(), door_ip_override=door_ip_override)

    # --- UDP

    def _udp_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                data, (src_ip, src_port) = self._udp_sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            except Exception as e:
                _log(f"[UDP] recv error: {e}")
                time.sleep(0.2)
                continue

            pkt = parse_ctrl_packet(data, src_ip=src_ip, src_port=src_port)
            if not pkt:
                continue

            invite = parse_call_invite(pkt)
            if invite:
                self._handle_call_invite(invite)
                continue

            # 来自当前门禁的任何控制数据包都会更新活跃状态
            with self._session_lock:
                if self._session and src_ip == self._session.door_ip:
                    self._session.last_seen_ts = time.monotonic()

    def _udp_send(self, dst_ip: str, payload: bytes) -> None:
        # 门禁设备可能期望源端口保持稳定（14301），
        # 因此使用与接收路径相同的绑定套接字发送
        with self._udp_send_lock:
            self._udp_sock.sendto(payload, (dst_ip, self._cfg.udp_port))

    def _next_management_msg_id(self) -> int:
        with self._session_lock:
            msg_id = self._management_tx_msg_id
            self._management_tx_msg_id += 1
            if self._management_tx_msg_id > 0xFFFFFFFF:
                self._management_tx_msg_id = 1
            return msg_id

    def _management_heartbeat_worker(self) -> None:
        interval_s = max(1.0, float(self._cfg.management_heartbeat_interval_s))
        while not self._stop_event.is_set():
            try:
                msg_id = self._next_management_msg_id()
                payload = build_management_heartbeat(
                    msg_id=msg_id,
                    management_id_type=self._cfg.management_id_type,
                    payload_tail=self._cfg.management_heartbeat_payload_tail,
                )
                with self._udp_send_lock:
                    self._udp_sock.sendto(
                        payload,
                        (self._cfg.management_heartbeat_host, self._cfg.management_heartbeat_port),
                    )
                _log(
                    "[MGMT] heartbeat -> "
                    f"{self._cfg.management_heartbeat_host}:{self._cfg.management_heartbeat_port} "
                    f"({len(payload)} bytes)"
                )
            except Exception as e:
                _log(f"[MGMT] heartbeat failed: {e}")

            if self._stop_event.wait(interval_s):
                break

    # --- 呼叫处理

    def _handle_call_invite(self, invite: CallInvite) -> None:
        door_ip = invite.door_ip
        door_id = self._id_by_ip.get(door_ip, "unknown")

        now = time.monotonic()
        publish_ignored = False
        publish_incoming = False
        start_new = False
        with self._session_lock:
            if self._session is None:
                start_new = True
            elif self._session.door_ip != door_ip:
                # 单呼叫策略：忙碌时忽略其他门禁
                publish_ignored = True
            else:
                # 同一门禁；刷新会话信息并避免对同一 msg_id 重复应答
                self._session.last_seen_ts = now
                if invite.invite_msg_id not in self._session.replied_invite_msg_ids:
                    self._session.replied_invite_msg_ids.add(invite.invite_msg_id)
                # 保持最新的 session_id/ids
                self._session.invite = invite
                if self._session.state == "ringing":
                    repeat_s = self._cfg.mqtt_incoming_call_repeat_s
                    if repeat_s > 0 and (now - self._session.last_incoming_call_event_ts) >= repeat_s:
                        self._session.last_incoming_call_event_ts = now
                        publish_incoming = True

        if publish_ignored:
            self._publish_event(door_id, "incoming_call_ignored", reason="busy_with_other_call")
            return

        if start_new:
            # 如果用户正在查看其他门禁的空闲视频/音频，来电门禁与之不同时需要
            # 自动发送关闭指令，避免两路门禁同时推流到同一 RTP 端口导致混流。
            self._auto_close_idle_media(keep_door_id=door_id, reason="incoming_call")
            with self._session_lock:
                self._session = CallSession(
                    door_id=door_id,
                    door_ip=door_ip,
                    invite=invite,
                    replied_invite_msg_ids={invite.invite_msg_id},
                )
                self._session.last_incoming_call_event_ts = now
            _log(f"[CALL] incoming from {door_ip} (door_id={door_id}) session_id={invite.session_id.hex()}")
            self._rtsp.ensure_video()
            self._publish_media_state("call", door_id=door_id, door_ip=door_ip, mode="video")
            self._bell.start()
            publish_incoming = True

        if publish_incoming:
            rtsp_host = self._rtsp_host_for(door_ip)
            self._publish_event(
                door_id,
                "incoming_call",
                door_ip=door_ip,
                session_id=invite.session_id.hex(),
                video_rtsp=f"rtsp://{rtsp_host}:{self._cfg.rtsp_video_port}{self._cfg.rtsp_video_mount}",
            )

        # 对每个邀请 msg_id 回复"已连接"（仅在未忙于其他呼叫时）
        try:
            ack = build_connected_ack(invite)
            self._udp_send(door_ip, ack)
        except Exception as e:
            _log(f"[CALL] failed to send connected ack: {e}")

    def _auto_close_idle_media(self, *, keep_door_id: str, reason: str) -> None:
        with self._session_lock:
            open_doors = set(self._idle_open_doors) | set(self._idle_video_hb.keys())
            to_close = sorted(d for d in open_doors if d != keep_door_id)
            for d in to_close:
                self._idle_open_doors.discard(d)

        if not to_close:
            return

        _log(f"[MEDIA] auto exit idle media: close={to_close} keep={keep_door_id} reason={reason}")
        for d in to_close:
            # 停止空闲视频心跳，避免 exit 后仍被 hb 维持在推流状态
            self._stop_idle_video_hb(d, join_timeout_s=0.0)
            self._stop_audio_uplink(d, join_timeout_s=0.0)

            door_ip = self._cfg.door_ip_by_id.get(d)
            if not door_ip:
                _log(f"[MEDIA] auto exit skipped (unknown door id): {d!r}")
                continue
            self._send_idle_control(d, door_ip, "exit(auto)")

        with self._session_lock:
            any_open = bool(self._idle_open_doors or self._idle_video_hb)
        if not any_open:
            self._publish_media_state("off")

    def _answer_call(self) -> None:
        with self._session_lock:
            session = self._session
            if not session or session.state != "ringing":
                return
            session.state = "answered"
            invite = session.invite
            door_id = session.door_id
            door_ip = session.door_ip

        _log(f"[CALL] answer door_id={door_id} door_ip={door_ip}")
        self._bell.stop("answered")
        self._rtsp.ensure_audio()

        # 发送一次 b1，然后启动 b3 心跳
        self._send_answer_action()
        self._start_answer_heartbeat()
        self._start_audio_uplink(door_id, door_ip, reason="answer")

        rtsp_host = self._rtsp_host_for(door_ip)
        self._publish_event(
            door_id,
            "answered",
            door_ip=door_ip,
            session_id=invite.session_id.hex(),
            audio_rtsp=f"rtsp://{rtsp_host}:{self._cfg.rtsp_audio_port}{self._cfg.rtsp_audio_mount}",
        )

    def _hangup_call(self, *, reason: str, send_b2: bool = True) -> None:
        with self._session_lock:
            session = self._session
            if not session:
                return
            door_id = session.door_id
            door_ip = session.door_ip
            invite = session.invite
            self._session = None

        _log(f"[CALL] hangup door_id={door_id} door_ip={door_ip} reason={reason}")
        self._bell.stop("hangup")
        self._stop_audio_uplink(door_id)

        # 停止心跳
        session.heartbeat_stop.set()
        if session.heartbeat_thread and session.heartbeat_thread.is_alive():
            session.heartbeat_thread.join(timeout=0.5)

        if send_b2:
            try:
                msg_id = session.tx_msg_id
                session.tx_msg_id += 1
                pkt = build_hangup(msg_id=msg_id, invite=invite)
                self._udp_send(door_ip, pkt)
            except Exception as e:
                _log(f"[CALL] failed to send hangup: {e}")

        self._publish_event(door_id, "ended", door_ip=door_ip, session_id=invite.session_id.hex(), reason=reason)
        self._publish_media_state("off")

    def _schedule_unlock_auto_close(self, *, door_id: str, door_ip: str, session_id: str = "") -> None:
        delay_s = max(0.0, float(self._cfg.unlock_auto_close_s))
        with self._session_lock:
            token = self._unlock_auto_close_tokens.get(door_id, 0) + 1
            self._unlock_auto_close_tokens[door_id] = token

        thread = threading.Thread(
            target=self._unlock_auto_close_worker,
            args=(door_id, door_ip, session_id, token, delay_s),
            name=f"UnlockAutoClose-{door_id}",
            daemon=True,
        )
        thread.start()
        target = f"session={session_id}" if session_id else "idle_media"
        _log(f"[MEDIA] unlock auto close scheduled door_id={door_id} target={target} delay={delay_s:g}s")

    def _unlock_auto_close_worker(self, door_id: str, door_ip: str, session_id: str, token: int, delay_s: float) -> None:
        if self._stop_event.wait(delay_s):
            return

        with self._session_lock:
            if self._unlock_auto_close_tokens.get(door_id) != token:
                return
            session = self._session
            if session_id:
                should_hangup = bool(
                    session
                    and session.door_id == door_id
                    and session.invite.session_id.hex() == session_id
                )
                should_exit_idle = False
            else:
                should_hangup = False
                should_exit_idle = bool(
                    session is None
                    and (door_id in self._idle_open_doors or door_id in self._idle_video_hb)
                )

        if should_hangup:
            _log(f"[MEDIA] unlock auto hangup door_id={door_id} session={session_id}")
            self._hangup_call(reason="unlock_auto_close", send_b2=True)
            return

        if should_exit_idle:
            _log(f"[MEDIA] unlock auto exit idle media door_id={door_id}")
            self._send_idle_control(door_id, door_ip, "exit(unlock_auto_close)")
            self._stop_idle_video_hb(door_id)
            self._stop_audio_uplink(door_id)
            with self._session_lock:
                self._idle_open_doors.discard(door_id)
                any_open = bool(self._idle_open_doors or self._idle_video_hb)
            if not any_open:
                self._publish_media_state("off")
            return

        _log(f"[MEDIA] unlock auto close skipped door_id={door_id}")

    def _send_answer_action(self) -> None:
        with self._session_lock:
            session = self._session
            if not session:
                return
            invite = session.invite
            door_ip = session.door_ip
            msg_id = session.tx_msg_id
            session.tx_msg_id += 1

        try:
            pkt = build_answer_action(msg_id=msg_id, invite=invite)
            self._udp_send(door_ip, pkt)
        except Exception as e:
            _log(f"[CALL] send answer action failed: {e}")

    def _start_answer_heartbeat(self) -> None:
        with self._session_lock:
            session = self._session
            if not session:
                return
            if session.heartbeat_thread and session.heartbeat_thread.is_alive():
                return
            session.heartbeat_stop.clear()
            session.heartbeat_thread = threading.Thread(
                target=self._answer_heartbeat_worker,
                name="AnswerHeartbeat",
                daemon=True,
            )
            session.heartbeat_thread.start()

    def _answer_heartbeat_worker(self) -> None:
        while not self._stop_event.is_set():
            with self._session_lock:
                session = self._session
                if not session or session.state != "answered":
                    return
                if session.heartbeat_stop.is_set():
                    return
                invite = session.invite
                door_ip = session.door_ip
                msg_id = session.tx_msg_id
                session.tx_msg_id += 1
            try:
                pkt = build_answer_heartbeat(msg_id=msg_id, invite=invite)
                self._udp_send(door_ip, pkt)
            except Exception as e:
                _log(f"[CALL] send heartbeat failed: {e}")
            time.sleep(1.0)

    # --- 本地 I/O

    def _button_enabled(self) -> bool:
        with self._session_lock:
            return bool(self._session and self._session.state == "ringing")

    def _on_button_pressed(self) -> None:
        # 响铃期间自动开锁 + 挂断
        with self._session_lock:
            session = self._session
            if not session or session.state != "ringing":
                return
            door_id = session.door_id
            door_ip = session.door_ip
            invite = session.invite
            msg_id = session.tx_msg_id
            session.tx_msg_id += 1

        _log(f"[CALL] button pressed -> auto unlock + hangup door_id={door_id} door_ip={door_ip}")
        try:
            unlock = build_unlock(msg_id=msg_id, invite=invite)
            self._udp_send(door_ip, unlock)
            self._publish_event(door_id, "auto_unlock", door_ip=door_ip)
        except Exception as e:
            _log(f"[CALL] auto unlock failed: {e}")

        self._hangup_call(reason="button_auto_unlock", send_b2=True)

    # --- 命令处理

    def _handle_cmd(self, door_id: str, cmd: str, *, door_ip_override: str = "") -> None:
        with self._session_lock:
            session = self._session
            active = session is not None
            active_door_id = session.door_id if session else None

        resolved_door_id = door_id
        door_ip = self._cfg.door_ip_by_id.get(door_id)
        if not door_ip and session and door_id == "current":
            resolved_door_id = session.door_id
            door_ip = session.door_ip
        elif not door_ip and session and door_id == "unknown" and session.door_id == "unknown":
            door_ip = session.door_ip

        if not door_ip:
            _log(f"[MQTT] unknown door id: {door_id!r}")
            return

        if door_ip_override:
            allowed_ips = set(self._cfg.door_ips_by_id.get(resolved_door_id, []))
            if door_ip_override not in allowed_ips:
                _log(
                    f"[MQTT] door_ip override rejected door_id={resolved_door_id} "
                    f"door_ip={door_ip_override!r}"
                )
                return
            door_ip = door_ip_override

        # 注意：在呼叫活动期间，我们刻意限制某些命令
        # 以避免混淆门禁状态机（video/audio/exit）
        if cmd in {"answer", "pickup"}:
            if not active or resolved_door_id != active_door_id:
                _log(f"[MQTT] answer ignored (no matching call) door_id={door_id} resolved={resolved_door_id}")
                return
            self._answer_call()
            return

        if cmd in {"hangup", "bye", "end"}:
            if not active or resolved_door_id != active_door_id:
                _log(f"[MQTT] hangup ignored (no matching call) door_id={door_id} resolved={resolved_door_id}")
                return
            self._hangup_call(reason="mqtt_hangup", send_b2=True)
            return

        if cmd in {"unlock", "open"}:
            # 在活动呼叫期间，优先使用当前会话；空闲时按门禁 ID 动态生成 a0。
            with self._session_lock:
                session = self._session
                can_dynamic = bool(session and session.door_id == resolved_door_id)
                idle_media_open = bool(resolved_door_id in self._idle_open_doors or resolved_door_id in self._idle_video_hb)
                if can_dynamic:
                    invite = session.invite
                    active_session_id = invite.session_id.hex()
                    send_ip = session.door_ip
                    msg_id = session.tx_msg_id
                    session.tx_msg_id += 1
                else:
                    active_session_id = ""
                    send_ip = door_ip
                    msg_id = 0
                    invite = None
            unlock_sent = False
            failure_reason = ""
            unlock_target_ip = send_ip if can_dynamic else door_ip
            unlock_mode = "active_call" if can_dynamic else "idle"
            if can_dynamic:
                try:
                    pkt = build_unlock(msg_id=msg_id, invite=invite)
                    self._udp_send(send_ip, pkt)
                    unlock_sent = True
                    _log(f"[UDP] unlock(dynamic) -> {send_ip}:{self._cfg.udp_port}")
                except Exception as e:
                    failure_reason = "udp_send_failed"
                    _log(f"[UDP] unlock(dynamic) failed: {e}")
            else:
                msg_id = self._next_idle_msg_id()
                invite = self._make_idle_unlock_invite(door_id=resolved_door_id, door_ip=door_ip, msg_id=msg_id)
                if invite is None:
                    self._publish_event(
                        resolved_door_id,
                        "unlock_failed",
                        door_ip=door_ip,
                        source="mqtt",
                        mode=unlock_mode,
                        reason="missing_device_mapping",
                    )
                    return
                try:
                    pkt = build_unlock(msg_id=msg_id, invite=invite)
                    self._udp_send(door_ip, pkt)
                    unlock_sent = True
                    _log(f"[UDP] unlock(dynamic-idle) -> {door_ip}:{self._cfg.udp_port}")
                except Exception as e:
                    failure_reason = "udp_send_failed"
                    _log(f"[UDP] unlock(dynamic-idle) failed: {e}")

            if not unlock_sent:
                self._publish_event(
                    resolved_door_id,
                    "unlock_failed",
                    door_ip=unlock_target_ip,
                    source="mqtt",
                    mode=unlock_mode,
                    reason=failure_reason or "unknown",
                )
                return

            event_fields = {
                "door_ip": unlock_target_ip,
                "source": "mqtt",
                "mode": unlock_mode,
            }
            if active_session_id:
                event_fields["session_id"] = active_session_id
            self._publish_event(resolved_door_id, "unlock_dispatched", **event_fields)

            if can_dynamic:
                self._schedule_unlock_auto_close(door_id=resolved_door_id, door_ip=send_ip, session_id=active_session_id)
            elif idle_media_open:
                self._schedule_unlock_auto_close(door_id=resolved_door_id, door_ip=door_ip)
            return

        # 呼叫期间，不转发打开视频/音频命令
        if active and cmd in {"video", "audio", "exit"}:
            _log(f"[MQTT] cmd ignored during call: {cmd}")
            return

        if cmd == "video":
            self._auto_close_idle_media(keep_door_id=resolved_door_id, reason="mqtt_video")
            self._rtsp.ensure_video()
            if not self._send_idle_control(resolved_door_id, door_ip, "video"):
                return
            self._start_idle_video_hb(resolved_door_id, door_ip)
            with self._session_lock:
                self._idle_open_doors.add(resolved_door_id)
            self._publish_media_state("video", door_id=resolved_door_id, door_ip=door_ip, mode="video")
            return

        if cmd == "audio":
            self._auto_close_idle_media(keep_door_id=resolved_door_id, reason="mqtt_audio")
            # Prime the video RTP path before starting idle audio.
            self._rtsp.ensure_video()
            self._start_udp_drain(
                name=f"idle-video-prime-{resolved_door_id}",
                port=self._cfg.video_udp_port,
                duration_s=12.0,
            )
            with self._session_lock:
                video_hb_active = resolved_door_id in self._idle_video_hb
            if not video_hb_active:
                if not self._send_idle_control(resolved_door_id, door_ip, "video"):
                    return
                self._start_idle_video_hb(resolved_door_id, door_ip)
                time.sleep(0.8)
            self._rtsp.ensure_audio()
            if not self._send_idle_control(resolved_door_id, door_ip, "audio"):
                return
            self._start_audio_uplink(resolved_door_id, door_ip, reason="idle_audio")
            with self._session_lock:
                self._idle_open_doors.add(resolved_door_id)
            self._publish_media_state("audio", door_id=resolved_door_id, door_ip=door_ip, mode="audio")
            return

        if cmd in {"exit", "stop", "close"}:
            self._send_idle_control(resolved_door_id, door_ip, "exit")
            self._stop_idle_video_hb(resolved_door_id)
            self._stop_audio_uplink(resolved_door_id)
            with self._session_lock:
                self._idle_open_doors.discard(resolved_door_id)
                any_open = bool(self._idle_open_doors or self._idle_video_hb)
            if not any_open:
                self._publish_media_state("off")
            return

        _log(f"[MQTT] unknown cmd: {cmd!r}")

    def _build_idle_control(self, door_id: str, tag: str) -> Optional[bytes]:
        target_id_type = self._target_id_type(door_id)
        if target_id_type is None:
            return None

        msg_id = self._next_idle_msg_id()
        kwargs = {
            "msg_id": msg_id,
            "indoor_id_type": self._indoor_id_type(door_id),
            "target_id_type": target_id_type,
        }
        try:
            if tag == "video":
                return build_idle_video(video_port=self._cfg.video_udp_port, **kwargs)
            if tag == "audio":
                return build_idle_audio(audio_port=self._cfg.audio_udp_port, **kwargs)
            if tag == "video_hb":
                return build_idle_video_heartbeat(video_port=self._cfg.video_udp_port, **kwargs)
            if tag.startswith("exit"):
                return build_idle_exit(**kwargs)
            _log(f"[UDP] unknown idle control tag: {tag}")
            return None
        except Exception as e:
            _log(f"[UDP] build {tag} failed: {e}")
            return None

    def _send_idle_control(self, door_id: str, door_ip: str, tag: str) -> bool:
        payload = self._build_idle_control(door_id, tag)
        if payload is None:
            return False
        try:
            self._udp_send(door_ip, payload)
            _log(f"[UDP] sent {tag} -> {door_ip}:{self._cfg.udp_port} ({len(payload)} bytes)")
            return True
        except Exception as e:
            _log(f"[UDP] send {tag} failed: {e}")
            return False

    # --- 可选：空闲视频保活

    def _start_idle_video_hb(self, door_id: str, door_ip: str) -> None:
        stop: threading.Event
        thread: threading.Thread
        with self._session_lock:
            session = self._session
            if session and session.door_id == door_id:
                return
            # 使用专用的轻量级心跳线程，不绑定到呼叫会话
            if door_id in self._idle_video_hb:
                return
            stop = threading.Event()
            thread = threading.Thread(
                target=self._idle_video_hb_worker,
                args=(door_id, door_ip, stop),
                name=f"IdleVideoHB-{door_id}",
                daemon=True,
            )
            self._idle_video_hb[door_id] = (stop, thread)
        thread.start()
        _log(f"[HB] idle video heartbeat started for door_id={door_id}")

    def _stop_idle_video_hb(self, door_id: str, *, join_timeout_s: float = 0.5) -> None:
        with self._session_lock:
            item = self._idle_video_hb.pop(door_id, None)
        if not item:
            return
        stop, thread = item
        stop.set()
        if join_timeout_s > 0 and thread.is_alive():
            thread.join(timeout=join_timeout_s)
        _log(f"[HB] idle video heartbeat stopped for door_id={door_id}")

    def _idle_video_hb_worker(self, door_id: str, door_ip: str, stop: threading.Event) -> None:
        while not self._stop_event.is_set() and not stop.is_set():
            with self._session_lock:
                if self._session is not None:
                    # 呼叫期间不发送
                    time.sleep(0.5)
                    continue
            self._send_idle_control(door_id, door_ip, "video_hb")
            time.sleep(1.0)

    # --- 音频 RTP 代理/上行保活

    def _start_audio_uplink(self, door_id: str, door_ip: str, *, reason: str) -> None:
        with self._session_lock:
            existing = self._audio_uplink.get(door_id)
            if existing and existing[1].is_alive():
                return

            for other_door_id, (other_stop, _other_thread) in list(self._audio_uplink.items()):
                if other_door_id != door_id:
                    other_stop.set()
                    self._audio_uplink.pop(other_door_id, None)

            stop = threading.Event()
            thread = threading.Thread(
                target=self._audio_uplink_worker,
                args=(door_id, door_ip, stop),
                name=f"AudioUplink-{door_id}",
                daemon=True,
            )
            self._audio_uplink[door_id] = (stop, thread)

        thread.start()
        _log(f"[RTP] audio uplink started door_id={door_id} door_ip={door_ip} reason={reason}")

    def _stop_audio_uplink(self, door_id: str, *, join_timeout_s: float = 0.5) -> None:
        with self._session_lock:
            item = self._audio_uplink.pop(door_id, None)
        if not item:
            return
        stop, thread = item
        stop.set()
        if join_timeout_s > 0 and thread.is_alive():
            thread.join(timeout=join_timeout_s)
        _log(f"[RTP] audio uplink stopped door_id={door_id}")

    def _stop_audio_uplinks(self) -> None:
        with self._session_lock:
            items = list(self._audio_uplink.items())
            self._audio_uplink.clear()
        for door_id, (stop, thread) in items:
            stop.set()
            if thread.is_alive():
                thread.join(timeout=0.5)
            _log(f"[RTP] audio uplink stopped door_id={door_id}")

    def _audio_uplink_worker(self, door_id: str, door_ip: str, stop: threading.Event) -> None:
        sock: Optional[socket.socket] = None
        forward_sock: Optional[socket.socket] = None
        input_sock: Optional[socket.socket] = None
        sent = 0
        sent_injected = 0
        forwarded = 0
        injected = 0
        send_errors = 0
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", self._cfg.audio_udp_port))
            sock.setblocking(False)

            forward_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            forward_addr = ("127.0.0.1", self._cfg.rtsp_audio_udp_port)

            input_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            input_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            input_sock.bind(("0.0.0.0", self._cfg.audio_uplink_input_port))
            input_sock.setblocking(False)

            ssrc = random.randrange(1, 0xFFFFFFFF)
            seq = random.randrange(0, 0xFFFF)
            rtp_ts = random.randrange(0, 0xFFFFFFFF)
            silence_payload = bytes([0xD5]) * 160  # PCMA silence, 20 ms at 8 kHz.
            input_payloads: deque[bytes] = deque(maxlen=50)
            try:
                local_addr = sock.getsockname()
            except OSError:
                local_addr = ("0.0.0.0", 0)
            _log(
                "[RTP] audio relay socket "
                f"door_id={door_id} local={local_addr[0]}:{local_addr[1]} "
                f"remote={door_ip}:{self._cfg.audio_udp_port} "
                f"rtsp_udp={forward_addr[0]}:{forward_addr[1]} "
                f"input_udp=0.0.0.0:{self._cfg.audio_uplink_input_port}"
            )

            next_send = time.monotonic()
            while not self._stop_event.is_set() and not stop.is_set():
                now = time.monotonic()
                wait_s = max(0.0, min(0.02, next_send - now))
                try:
                    readable, _, _ = select.select([sock, input_sock], [], [], wait_s)
                except OSError as e:
                    _log(f"[RTP] audio relay select failed door_id={door_id}: {e}")
                    break

                if sock in readable:
                    while True:
                        try:
                            data, addr = sock.recvfrom(4096)
                        except BlockingIOError:
                            break
                        except OSError as e:
                            _log(f"[RTP] audio relay recv failed door_id={door_id}: {e}")
                            break
                        if addr[0] != door_ip or len(data) <= 12:
                            continue
                        try:
                            forward_sock.sendto(data, forward_addr)
                            forwarded += 1
                        except OSError as e:
                            _log(f"[RTP] audio relay forward failed door_id={door_id}: {e}")
                            break

                if input_sock in readable:
                    while True:
                        try:
                            data, _addr = input_sock.recvfrom(4096)
                        except BlockingIOError:
                            break
                        except OSError as e:
                            _log(f"[RTP] audio input recv failed door_id={door_id}: {e}")
                            break
                        payload = data[12:] if len(data) > 12 and (data[0] & 0xC0) == 0x80 else data
                        if not payload:
                            continue
                        for offset in range(0, len(payload), 160):
                            chunk = payload[offset:offset + 160]
                            if len(chunk) < 160:
                                chunk = chunk + silence_payload[:160 - len(chunk)]
                            input_payloads.append(bytes(chunk))
                            injected += 1

                if time.monotonic() < next_send:
                    continue

                if input_payloads:
                    payload = input_payloads.popleft()
                    sent_injected += 1
                else:
                    payload = silence_payload

                header = (
                    bytes([0x80, 0x08])
                    + seq.to_bytes(2, "big")
                    + rtp_ts.to_bytes(4, "big")
                    + ssrc.to_bytes(4, "big")
                )
                try:
                    sock.sendto(header + payload, (door_ip, self._cfg.audio_udp_port))
                    sent += 1
                except OSError as e:
                    send_errors += 1
                    if send_errors <= 3 or send_errors % 100 == 0:
                        _log(f"[RTP] audio uplink send failed door_id={door_id}: {e}")
                seq = (seq + 1) & 0xFFFF
                rtp_ts = (rtp_ts + 160) & 0xFFFFFFFF
                next_send += 0.02
                if next_send < time.monotonic() - 0.2:
                    next_send = time.monotonic()
        except OSError as e:
            _log(f"[RTP] audio uplink failed door_id={door_id}: {e}")
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            if forward_sock is not None:
                try:
                    forward_sock.close()
                except Exception:
                    pass
            if input_sock is not None:
                try:
                    input_sock.close()
                except Exception:
                    pass
            with self._session_lock:
                item = self._audio_uplink.get(door_id)
                if item and item[1] is threading.current_thread():
                    self._audio_uplink.pop(door_id, None)
            _log(
                f"[RTP] audio relay exited door_id={door_id} "
                f"sent={sent} sent_input={sent_injected} input_chunks={injected} forwarded={forwarded}"
            )

    # --- 空闲音频辅助：短时接收视频 RTP

    def _start_udp_drain(self, *, name: str, port: int, duration_s: float) -> None:
        with self._session_lock:
            item = self._udp_drains.get(name)
            if item and item[1].is_alive():
                return

            stop = threading.Event()
            thread = threading.Thread(
                target=self._udp_drain_worker,
                args=(name, int(port), float(duration_s), stop),
                name=f"UDPDrain-{name}",
                daemon=True,
            )
            self._udp_drains[name] = (stop, thread)

        thread.start()

    def _stop_udp_drains(self) -> None:
        with self._session_lock:
            items = list(self._udp_drains.items())
            self._udp_drains.clear()
        for _name, (stop, _thread) in items:
            stop.set()

    def _udp_drain_worker(self, name: str, port: int, duration_s: float, stop: threading.Event) -> None:
        sock: Optional[socket.socket] = None
        count = 0
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            sock.bind(("0.0.0.0", port))
            sock.settimeout(0.2)
            _log(f"[RTP] drain started name={name} port={port} duration={duration_s:g}s")

            deadline = time.monotonic() + duration_s
            while not self._stop_event.is_set() and not stop.is_set() and time.monotonic() < deadline:
                try:
                    sock.recvfrom(2048)
                    count += 1
                except socket.timeout:
                    continue
                except OSError:
                    break
        except OSError as e:
            _log(f"[RTP] drain skipped name={name} port={port}: {e}")
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            with self._session_lock:
                item = self._udp_drains.get(name)
                if item and item[1] is threading.current_thread():
                    self._udp_drains.pop(name, None)
            _log(f"[RTP] drain stopped name={name} port={port} packets={count}")

    # --- 看门狗

    def _watchdog_worker(self) -> None:
        while not self._stop_event.is_set():
            time.sleep(1.0)

            hangup_reason: Optional[str] = None
            publish_incoming = False
            door_ip = ""
            door_id = ""
            session_id = ""

            now = time.monotonic()
            with self._session_lock:
                session = self._session
                if not session:
                    continue
                age = now - session.created_ts
                idle = now - session.last_seen_ts
                state = session.state

                if state == "ringing" and age > self._cfg.ringing_timeout_s:
                    hangup_reason = "ringing_timeout"
                elif state == "answered" and idle > self._cfg.active_timeout_s:
                    hangup_reason = "active_timeout"
                elif state == "ringing":
                    repeat_s = self._cfg.mqtt_incoming_call_repeat_s
                    if repeat_s > 0 and (now - session.last_incoming_call_event_ts) >= repeat_s:
                        session.last_incoming_call_event_ts = now
                        publish_incoming = True
                        door_ip = session.door_ip
                        door_id = session.door_id
                        session_id = session.invite.session_id.hex()

            # 超时在锁外强制执行，以便挂断可以执行 I/O、
            # 发布 MQTT、停止门铃等，而不持有会话互斥锁
            if hangup_reason:
                self._hangup_call(reason=hangup_reason, send_b2=True)
                continue

            if publish_incoming:
                rtsp_host = self._rtsp_host_for(door_ip)
                self._publish_event(
                    door_id,
                    "incoming_call",
                    door_ip=door_ip,
                    session_id=session_id,
                    video_rtsp=f"rtsp://{rtsp_host}:{self._cfg.rtsp_video_port}{self._cfg.rtsp_video_mount}",
                )


def main() -> None:
    cfg = Config.load()
    gw = Gateway(cfg)
    gw.start()
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        _log("exit (KeyboardInterrupt)")
    finally:
        gw.stop()


if __name__ == "__main__":
    main()
