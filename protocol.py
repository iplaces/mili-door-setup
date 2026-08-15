#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from __future__ import annotations

import binascii
import struct
from dataclasses import dataclass
from typing import Optional


_PREAMBLE = bytes.fromhex("08ff0108")
_MAGIC = b"SG\x00\x00"

# 本文件解析并构建 UDP/14301 门禁控制帧。
# 保留字段使用协议常量，ID、端口和命令按消息结构组装。
#
# 本文件使用的术语：
# - 外层数据包：0x08ff0108 ... 'SG\\0\\0' + msg_id/kind/body_len + body
# - kind：外层消息类型字段，0x17 表示呼叫邀请，0x33 表示控制应答
# - body：负载，通常包含标记 `aa f0 <cmd>`


@dataclass(frozen=True)
class CtrlPacket:
    src_ip: str
    src_port: int
    msg_id: int
    kind: int  # outer type (u32), e.g. 0x17 invite / 0x33 ack+actions
    body_len: int
    body: bytes
    raw: bytes


@dataclass(frozen=True)
class CallInvite:
    door_ip: str
    door_id_type: bytes  # 5 bytes, endswith 0x31
    user_id_type: bytes  # 5 bytes, endswith 0x32
    session_id: bytes  # 4 bytes
    invite_msg_id: int  # outer msg_id (u32 LE), equals body[0:4]
    raw_packet: CtrlPacket


def _u32_le(b: bytes) -> int:
    return struct.unpack("<I", b)[0]


def _u16_le(b: bytes) -> int:
    return struct.unpack("<H", b)[0]


def parse_ctrl_packet(data: bytes, *, src_ip: str, src_port: int) -> Optional[CtrlPacket]:
    """
    将 UDP/14301 负载解析为 CtrlPacket。

    布局（数值字段为小端序，偏移量以字节为单位）：
      0x00: 08ff0108
      0x04: 12 字节保留
      0x10: 'SG\\0\\0'
      0x14: msg_id (u32)
      0x18: kind   (u32)
      0x1C: reserved (u16)
      0x1E: body_len (u16)
      0x20: body[body_len]
    """
    if len(data) < 0x20:
        return None
    if data[0:4] != _PREAMBLE:
        return None
    if data[0x10:0x14] != _MAGIC:
        return None

    msg_id = _u32_le(data[0x14:0x18])
    kind = _u32_le(data[0x18:0x1C])
    body_len = _u16_le(data[0x1E:0x20])

    end = 0x20 + body_len
    if end > len(data):
        return None
    body = data[0x20:end]

    return CtrlPacket(
        src_ip=src_ip,
        src_port=src_port,
        msg_id=msg_id,
        kind=kind,
        body_len=body_len,
        body=body,
        raw=data,
    )


def extract_cmd(body: bytes) -> Optional[int]:
    """
    使用标记 `aa f0 <cmd>` 从 body 中提取命令字节。
    当标记不存在时返回 None。

    这是一个用于调试工具的小辅助函数；网关本身主要匹配完整消息
    （邀请 vs 非邀请）。
    """
    idx = body.find(b"\xaa\xf0")
    if idx == -1 or idx + 2 >= len(body):
        return None
    return body[idx + 2]


def _extract_id_types_from_body(body: bytes) -> Optional[tuple[bytes, bytes]]:
    """
    提取呼叫邀请中的 5 字节 id_type 字段：
      body[0x10:0x15] = <id><type>
      body[0x1C:0x21] = <id><type>
    """
    if len(body) < 0x21:
        return None
    a = body[0x10:0x15]
    b = body[0x1C:0x21]
    if len(a) != 5 or len(b) != 5:
        return None
    return a, b


def parse_call_invite(pkt: CtrlPacket) -> Optional[CallInvite]:
    """
    从 CtrlPacket 解析"来电"邀请。

    识别规则：
      - kind == 0x17 or 0x21
      - body_len == 203 (0xCB)
      - body 包含 `aa f0 b0`
      - session_id 位于 `aa f0 b0 0001a300` 段之后的 4 字节
    """
    if pkt.kind not in (0x17, 0x21) or pkt.body_len != 203:
        return None

    body = pkt.body
    if len(body) < 60:
        return None

    if _u32_le(body[0:4]) != pkt.msg_id:
        # body 开头必须重复外层 msg_id。
        return None

    marker = body.find(b"\xaa\xf0\xb0")
    if marker == -1:
        return None
    # 期望格式：`aa f0 b0 00 01 a3 00 <session_id:4>`
    sid_off = marker + 3 + 4
    if sid_off + 4 > len(body):
        return None
    session_id = body[sid_off : sid_off + 4]

    id_types = _extract_id_types_from_body(body)
    if not id_types:
        return None
    id1, id2 = id_types

    # 尾部类型 0x30/0x31 表示门口机，0x32 表示室内机。
    door_id_type = None
    user_id_type = None
    for candidate in (id1, id2):
        if candidate[-1] in (0x30, 0x31):
            door_id_type = candidate
        elif candidate[-1] == 0x32:
            user_id_type = candidate

    if door_id_type is None or user_id_type is None:
        return None

    return CallInvite(
        door_ip=pkt.src_ip,
        door_id_type=door_id_type,
        user_id_type=user_id_type,
        session_id=session_id,
        invite_msg_id=pkt.msg_id,
        raw_packet=pkt,
    )


def _build_outer_packet(*, msg_id: int, kind: int, body: bytes) -> bytes:
    # UDP 控制消息的通用外层帧。
    header = bytearray()
    header += _PREAMBLE
    header += b"\x00" * 12
    header += _MAGIC
    header += struct.pack("<I", msg_id)
    header += struct.pack("<I", kind)
    header += struct.pack("<H", 0)  # reserved
    header += struct.pack("<H", len(body))
    return bytes(header) + body


_ID_GAP = bytes.fromhex("00010000000000")  # 7 bytes between id_type fields

# "已连接/端口协商"消息使用的尾部段（kind=0x33, body_len=74）
_CONNECTED_TAIL = bytes.fromhex(
    "00f0b000012200b40000000000"
    "bc7ab27a"  # 音频/视频端口：31420/31410（小端序，对应 config.json 的 udp.audio_port/udp.video_port）
    "0114050000401f0000000000000000000100000000000000"
)


def build_connected_ack(invite: CallInvite) -> bytes:
    """
    为给定的呼叫邀请构建"已连接"响应。

    此消息没有命令标记（`aa f0`），使用 kind=0x33、body_len=0x4A。

    以下字段从邀请中填充：
      - msg_id (u32)
      - door_id_type (5 字节)
      - user_id_type (4+1 字节)
    """
    msg_id = invite.invite_msg_id
    door_id_type = invite.door_id_type
    user_id = invite.user_id_type[:4]
    user_type = invite.user_id_type[4:5]  # single byte

    body = bytearray()
    body += struct.pack("<I", msg_id)
    body += bytes.fromhex("0101ff003200010000000000")  # 固定标志和保留字段
    body += door_id_type
    body += _ID_GAP
    body += user_id
    body += user_type
    body += _CONNECTED_TAIL

    if len(body) != 74:
        raise ValueError(f"connected body len mismatch: {len(body)} != 74")

    return _build_outer_packet(msg_id=msg_id, kind=0x33, body=bytes(body))


def build_management_heartbeat(
    *, msg_id: int, management_id_type: bytes, payload_tail: bytes
) -> bytes:
    """
    构建室内机向管理端/中心服务发送的在线心跳。

    使用室内机发往管理端 UDP/14301 的 `aa ff 62` 控制帧，
    与门口机通话心跳 `aa f0 b3` 分开。
    """
    if len(management_id_type) != 5:
        raise ValueError(f"management_id_type must be 5 bytes, got {len(management_id_type)}")
    if not payload_tail:
        raise ValueError("management heartbeat payload tail is required")

    body = bytearray()
    body += struct.pack("<I", msg_id)
    body += bytes.fromhex("0101ff003200010000000000")
    body += management_id_type
    body += _ID_GAP
    body += bytes.fromhex("0000000032")
    body += payload_tail

    return _build_outer_packet(msg_id=msg_id, kind=0x33, body=bytes(body))


def build_answer_action(*, msg_id: int, invite: CallInvite) -> bytes:
    """
    构建 b1（接听动作）。

    body 中的关键标记是：`aa f0 b1 ... <session_id>`
    """
    door_id_type = invite.door_id_type
    user_id = invite.user_id_type[:4]
    user_type = invite.user_id_type[4:5]
    session_id = invite.session_id

    body = bytearray()
    body += struct.pack("<I", msg_id)
    body += bytes.fromhex("0101ff003200010000000000")  # 固定标志和保留字段
    body += door_id_type
    body += _ID_GAP
    body += user_id
    body += user_type
    body += bytes.fromhex("aaf0b100010500")
    body += session_id
    body += bytes.fromhex("04")

    return _build_outer_packet(msg_id=msg_id, kind=0x33, body=bytes(body))


def build_answer_heartbeat(*, msg_id: int, invite: CallInvite) -> bytes:
    """
    构建 b3（接听心跳 1Hz）。

    门禁设备期望在接听后每秒收到此数据包，否则可能会在其侧挂断通话。
    """
    door_id_type = invite.door_id_type
    user_id = invite.user_id_type[:4]
    user_type = invite.user_id_type[4:5]
    session_id = invite.session_id

    body = bytearray()
    body += struct.pack("<I", msg_id)
    body += bytes.fromhex("0101ff003200010000000000")  # 固定标志和保留字段
    body += door_id_type
    body += _ID_GAP
    body += user_id
    body += user_type
    body += bytes.fromhex("aaf0b300010400")
    body += session_id

    return _build_outer_packet(msg_id=msg_id, kind=0x33, body=bytes(body))


def build_hangup(*, msg_id: int, invite: CallInvite) -> bytes:
    """
    构建 b2（结束/挂断）。

    标记：`aa f0 b2 ... <session_id>`
    """
    door_id_type = invite.door_id_type
    user_id = invite.user_id_type[:4]
    user_type = invite.user_id_type[4:5]
    session_id = invite.session_id

    body = bytearray()
    body += struct.pack("<I", msg_id)
    body += bytes.fromhex("0101ff003200010000000000")  # 固定标志和保留字段
    body += door_id_type
    body += _ID_GAP
    body += user_id
    body += user_type
    body += bytes.fromhex("aaf0b200010400")
    body += session_id

    return _build_outer_packet(msg_id=msg_id, kind=0x33, body=bytes(body))


def build_unlock(*, msg_id: int, invite: CallInvite) -> bytes:
    """
    构建 a0（开锁）控制帧。
    """
    door_id_type = invite.door_id_type
    user_id = invite.user_id_type[:4]
    user_type = invite.user_id_type[4:5]

    body = bytearray()
    body += struct.pack("<I", msg_id)
    # 开锁帧使用 0101 标志。
    body += bytes.fromhex("010101003200010000000000")
    body += door_id_type
    body += _ID_GAP
    body += user_id
    body += user_type
    body += bytes.fromhex("aaf0a000010000")

    return _build_outer_packet(msg_id=msg_id, kind=0x33, body=bytes(body))


def _build_idle_control(
    *,
    msg_id: int,
    indoor_id_type: bytes,
    target_id_type: bytes,
    flags: bytes,
    tail: bytes,
) -> bytes:
    if len(indoor_id_type) != 5:
        raise ValueError(f"indoor_id_type must be 5 bytes, got {len(indoor_id_type)}")
    if len(target_id_type) != 5:
        raise ValueError(f"target_id_type must be 5 bytes, got {len(target_id_type)}")

    body = bytearray()
    body += struct.pack("<I", msg_id)
    body += flags
    body += indoor_id_type
    body += _ID_GAP
    body += target_id_type
    body += tail
    return _build_outer_packet(msg_id=msg_id, kind=0x33, body=bytes(body))


def build_idle_video(
    *,
    msg_id: int,
    indoor_id_type: bytes,
    target_id_type: bytes,
    video_port: int,
) -> bytes:
    tail = bytearray()
    tail += bytes.fromhex("aaf0a100014200")
    tail += struct.pack("<H", video_port)
    tail += bytes.fromhex(
        "31010114050000401f0000000000000000000100000000000000000000000000000000"
        "0000000000000000000000000000000000000000000000000000000000"
    )
    return _build_idle_control(
        msg_id=msg_id,
        indoor_id_type=indoor_id_type,
        target_id_type=target_id_type,
        flags=bytes.fromhex("0101ff003200010000000000"),
        tail=bytes(tail),
    )


def build_idle_audio(
    *,
    msg_id: int,
    indoor_id_type: bytes,
    target_id_type: bytes,
    audio_port: int,
) -> bytes:
    tail = bytes.fromhex("aaf0a200010200") + struct.pack("<H", audio_port)
    return _build_idle_control(
        msg_id=msg_id,
        indoor_id_type=indoor_id_type,
        target_id_type=target_id_type,
        flags=bytes.fromhex("0101ff003200010000000000"),
        tail=tail,
    )


def build_idle_video_heartbeat(
    *,
    msg_id: int,
    indoor_id_type: bytes,
    target_id_type: bytes,
    video_port: int,
) -> bytes:
    tail = bytes.fromhex("aaf0a400010200") + struct.pack("<H", video_port)
    return _build_idle_control(
        msg_id=msg_id,
        indoor_id_type=indoor_id_type,
        target_id_type=target_id_type,
        flags=bytes.fromhex("0101ff003200010000000000"),
        tail=tail,
    )


def build_idle_exit(*, msg_id: int, indoor_id_type: bytes, target_id_type: bytes) -> bytes:
    return _build_idle_control(
        msg_id=msg_id,
        indoor_id_type=indoor_id_type,
        target_id_type=target_id_type,
        flags=bytes.fromhex("0101ff003200010000000000"),
        tail=bytes.fromhex("aaf0a300010000"),
    )


def hexlify(b: bytes) -> str:
    return binascii.hexlify(b).decode()
