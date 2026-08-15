#!/usr/bin/env python3
"""Local setup UI and subnet-independent discovery for Mili door stations."""

from __future__ import annotations

import argparse
import ipaddress
import json
import mimetypes
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from protocol import parse_call_invite, parse_ctrl_packet


CONTROL_PORT = 14301
VIDEO_PORT = 31410
UNIT_DOOR_PREFIXES = ("00:55:55:06:",)
INDOOR_PREFIXES = ("00:55:55:05:",)
COMMUNITY_GATE_PREFIXES = ("00:55:55:0c:", "00:55:55:0e:")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _mac_text(raw: bytes) -> str:
    return ":".join(f"{value:02x}" for value in raw)


def _ip_text(raw: bytes) -> str:
    return str(ipaddress.IPv4Address(raw))


def classify_mac(mac: str) -> str:
    normalized = mac.lower()
    if normalized.startswith(UNIT_DOOR_PREFIXES):
        return "unit_door"
    if normalized.startswith(INDOOR_PREFIXES):
        return "indoor"
    if normalized.startswith(COMMUNITY_GATE_PREFIXES):
        return "community_gate"
    return "other"


def derive_scan_network(address: str, prefixlen: int) -> ipaddress.IPv4Network | None:
    if not address or prefixlen <= 0:
        return None
    return ipaddress.ip_interface(f"{address}/{prefixlen}").network


class AdminClient:
    ALLOWED_COMMANDS = {
        "status",
        "network-plan",
        "network-apply",
        "network-confirm",
        "network-rollback",
        "config-activate",
    }

    def __init__(self, helper: Path, force_dry_run: bool = False) -> None:
        self.helper = helper
        self.force_dry_run = force_dry_run

    def call(self, command: str, *arguments: str, dry_run: bool = False) -> dict[str, Any]:
        if command not in self.ALLOWED_COMMANDS:
            raise ValueError(f"unsupported administrator command: {command}")
        if not self.helper.exists():
            raise RuntimeError(f"administrator helper is not installed: {self.helper}")
        args = ["sudo", "-n", str(self.helper), command, *arguments]
        if (dry_run or self.force_dry_run) and command in {"network-apply", "config-activate"}:
            args.append("--dry-run")
        result = subprocess.run(args, check=False, capture_output=True, text=True, timeout=30)
        output = result.stdout.strip()
        try:
            payload = json.loads(output) if output else {}
        except json.JSONDecodeError as exc:
            raise RuntimeError(result.stderr.strip() or "administrator helper returned invalid output") from exc
        if result.returncode != 0 or not payload.get("ok"):
            raise RuntimeError(str(payload.get("error") or result.stderr.strip() or "administrator operation failed"))
        return dict(payload.get("result") or {})


@dataclass
class DeviceRecord:
    ip: str
    mac: str
    first_seen_ms: int = field(default_factory=_now_ms)
    last_seen_ms: int = field(default_factory=_now_ms)
    packets: int = 0
    sources: set[str] = field(default_factory=set)
    control_packets: int = 0
    video_packets: int = 0
    door_id_type: str = ""
    indoor_id_type: str = ""

    def touch(self, source: str) -> None:
        self.last_seen_ms = _now_ms()
        self.packets += 1
        self.sources.add(source)

    def as_dict(self) -> dict[str, Any]:
        device_type = classify_mac(self.mac)
        return {
            "ip": self.ip,
            "mac": self.mac,
            "type": device_type,
            "type_label": {
                "unit_door": "单元门口机候选",
                "indoor": "室内机",
                "community_gate": "非单元门设备",
                "other": "其他设备",
            }[device_type],
            "first_seen_ms": self.first_seen_ms,
            "last_seen_ms": self.last_seen_ms,
            "packets": self.packets,
            "sources": sorted(self.sources),
            "control_packets": self.control_packets,
            "video_packets": self.video_packets,
            "door_id_type": self.door_id_type,
            "indoor_id_type": self.indoor_id_type,
            "video_state": "detected" if self.video_packets else "unverified",
        }


class DiscoveryEngine:
    def __init__(self, interface: str) -> None:
        self.interface = interface
        self.lock = threading.RLock()
        self.devices: dict[str, DeviceRecord] = {}
        self.associated_ips: dict[str, dict[str, Any]] = {}
        self.observed_targets: set[str] = set()
        self.scan_status: dict[str, Any] = {
            "state": "idle",
            "stage": "等待扫描",
            "progress": 0,
            "error": "",
            "started_ms": 0,
            "finished_ms": 0,
        }
        self.interface_info = self._read_interface_info()
        self.raw_socket: socket.socket | None = None
        self.listener_error = ""
        self._start_listener()

    def _read_interface_info(self) -> dict[str, Any]:
        result = subprocess.run(
            ["ip", "-j", "addr", "show", "dev", self.interface],
            check=True,
            capture_output=True,
            text=True,
        )
        records = json.loads(result.stdout)
        if not records:
            raise RuntimeError(f"interface not found: {self.interface}")
        record = records[0]
        ipv4 = next(
            (item for item in record.get("addr_info", []) if item.get("family") == "inet"),
            {},
        )
        address = str(ipv4.get("local", ""))
        prefixlen = int(ipv4.get("prefixlen", 0) or 0)
        network = derive_scan_network(address, prefixlen)
        return {
            "name": self.interface,
            "mac": str(record.get("address", "")).lower(),
            "address": address,
            "prefixlen": prefixlen,
            "network": str(network) if network else "",
            "operstate": str(record.get("operstate", "UNKNOWN")),
        }

    def _start_listener(self) -> None:
        try:
            raw_socket = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.ntohs(3))
            raw_socket.bind((self.interface, 0))
            raw_socket.settimeout(0.5)
            self.raw_socket = raw_socket
        except OSError as exc:
            self.listener_error = str(exc)
            return
        thread = threading.Thread(target=self._listen_loop, name="door-discovery", daemon=True)
        thread.start()

    def _record(self, ip: str, mac: str, source: str) -> DeviceRecord | None:
        if not ip or ip == "0.0.0.0" or mac in {"", "00:00:00:00:00:00"}:
            return None
        if mac.lower() == self.interface_info["mac"]:
            return None
        with self.lock:
            record = self.devices.get(ip)
            if record is None or record.mac != mac.lower():
                record = DeviceRecord(ip=ip, mac=mac.lower())
                self.devices[ip] = record
            record.touch(source)
            return record

    def _listen_loop(self) -> None:
        assert self.raw_socket is not None
        while True:
            try:
                frame = self.raw_socket.recv(65535)
            except socket.timeout:
                continue
            except OSError as exc:
                self.listener_error = str(exc)
                return
            try:
                self._parse_frame(frame)
            except (ValueError, struct.error):
                continue

    def _parse_frame(self, frame: bytes) -> None:
        if len(frame) < 14:
            return
        src_mac = _mac_text(frame[6:12])
        ethertype = struct.unpack("!H", frame[12:14])[0]
        offset = 14
        if ethertype == 0x8100 and len(frame) >= 18:
            ethertype = struct.unpack("!H", frame[16:18])[0]
            offset = 18

        if ethertype == 0x0806 and len(frame) >= offset + 28:
            arp = frame[offset : offset + 28]
            sender_ip = _ip_text(arp[14:18])
            target_ip = _ip_text(arp[24:28])
            self.observed_targets.add(target_ip)
            self._record(sender_ip, src_mac, "arp")
            return

        if ethertype != 0x0800 or len(frame) < offset + 20:
            return
        ip_header = frame[offset:]
        ihl = (ip_header[0] & 0x0F) * 4
        if len(ip_header) < ihl + 8 or ip_header[9] != socket.IPPROTO_UDP:
            return
        src_ip = _ip_text(ip_header[12:16])
        dst_ip = _ip_text(ip_header[16:20])
        udp = ip_header[ihl:]
        src_port, dst_port, udp_length = struct.unpack("!HHH", udp[:6])
        payload = udp[8:udp_length]
        record = self._record(src_ip, src_mac, "udp")
        if record is None:
            return
        if src_port == VIDEO_PORT or dst_port == VIDEO_PORT:
            record.video_packets += 1
        if src_port != CONTROL_PORT and dst_port != CONTROL_PORT:
            return
        packet = parse_ctrl_packet(payload, src_ip=src_ip, src_port=src_port)
        if packet is None:
            return
        record.control_packets += 1
        invite = parse_call_invite(packet)
        if invite is not None:
            record.indoor_id_type = invite.door_id_type.hex()
            record.door_id_type = invite.user_id_type.hex()
            if dst_ip == self.interface_info["address"] and classify_mac(record.mac) == "unit_door":
                with self.lock:
                    self.associated_ips[src_ip] = {
                        "ip": src_ip,
                        "evidence": "incoming_call",
                        "observed_ms": _now_ms(),
                        "door_id_type": record.door_id_type,
                        "indoor_id_type": record.indoor_id_type,
                    }

    def _send_arp_request(self, target_ip: str) -> None:
        if self.raw_socket is None:
            return
        source_mac = bytes.fromhex(self.interface_info["mac"].replace(":", ""))
        source_ip = socket.inet_aton(self.interface_info["address"])
        target = socket.inet_aton(target_ip)
        ethernet = b"\xff" * 6 + source_mac + struct.pack("!H", 0x0806)
        arp = struct.pack("!HHBBH", 1, 0x0800, 6, 4, 1)
        arp += source_mac + source_ip + b"\x00" * 6 + target
        self.raw_socket.send(ethernet + arp)

    def start_scan(self) -> bool:
        with self.lock:
            if self.scan_status["state"] == "running":
                return False
            self.devices.clear()
            self.associated_ips.clear()
            self.scan_status = {
                "state": "running",
                "stage": "读取门禁网口",
                "progress": 2,
                "error": "",
                "started_ms": _now_ms(),
                "finished_ms": 0,
            }
        thread = threading.Thread(target=self._scan_worker, name="door-scan", daemon=True)
        thread.start()
        return True

    def reset_associations(self) -> None:
        with self.lock:
            self.associated_ips.clear()

    def _set_scan(self, **changes: Any) -> None:
        with self.lock:
            self.scan_status.update(changes)

    def _scan_worker(self) -> None:
        try:
            self.interface_info = self._read_interface_info()
            network = derive_scan_network(
                self.interface_info["address"], self.interface_info["prefixlen"]
            )
            if network is None:
                raise RuntimeError("门禁网口没有 IPv4 地址")
            if network.num_addresses > 4096:
                raise RuntimeError(f"扫描范围过大：{network}")
            if self.raw_socket is None:
                raise RuntimeError(f"无法打开二层监听：{self.listener_error or '需要 root 权限'}")

            targets = [
                str(ip)
                for ip in network.hosts()
                if str(ip) != self.interface_info["address"]
            ]
            self._set_scan(stage=f"扫描 {network}", progress=8)
            total = max(len(targets), 1)
            for pass_index in range(2):
                for index, target in enumerate(targets):
                    self._send_arp_request(target)
                    if index % 16 == 0:
                        progress = 8 + int(((pass_index * total + index) / (total * 2)) * 72)
                        self._set_scan(progress=progress)
                        time.sleep(0.012)
                time.sleep(0.7)

            self._set_scan(stage="整理扫描结果", progress=86)
            time.sleep(1.2)
            self._set_scan(
                state="complete",
                stage="扫描完成",
                progress=100,
                finished_ms=_now_ms(),
            )
        except Exception as exc:
            self._set_scan(
                state="error",
                stage="扫描失败",
                progress=100,
                error=str(exc),
                finished_ms=_now_ms(),
            )

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            devices = [record.as_dict() for record in self.devices.values()]
            scan = dict(self.scan_status)
            interface_info = dict(self.interface_info)
        devices.sort(key=lambda item: int(ipaddress.ip_address(item["ip"])))
        active_network = (
            ipaddress.ip_network(interface_info["network"], strict=False)
            if interface_info["network"]
            else None
        )
        visible = [
            item
            for item in devices
            if item["type"] != "community_gate"
            and (active_network is None or ipaddress.ip_address(item["ip"]) in active_network)
        ]
        records_by_ip = {item["ip"]: item for item in visible}
        associated = []
        with self.lock:
            association_records = list(self.associated_ips.values())
        for association in association_records:
            record = records_by_ip.get(association["ip"])
            if record is None:
                continue
            linked = dict(record)
            linked.update(association)
            associated.append(linked)
        associated.sort(key=lambda item: item["observed_ms"])
        counts = {
            "online": len(visible),
            "unit_candidates": sum(1 for item in visible if item["type"] == "unit_door"),
            "indoor": sum(1 for item in visible if item["type"] == "indoor"),
            "associated": len(associated),
        }
        return {
            "interface": interface_info,
            "scan": scan,
            "listener_error": self.listener_error,
            "counts": counts,
            "associated": associated,
            "devices": visible,
            "updated_ms": _now_ms(),
        }


class SetupApplication:
    def __init__(
        self,
        root: Path,
        interface: str,
        config_path: Path,
        pending_path: Path,
        admin: AdminClient,
    ) -> None:
        self.root = root
        self.config_path = config_path
        self.pending_path = pending_path
        self.admin = admin
        self.discovery = DiscoveryEngine(interface)
        self._system_cache: tuple[float, dict[str, Any]] = (0, {})

    def system_status(self) -> dict[str, Any]:
        now = time.monotonic()
        timestamp, value = self._system_cache
        if now - timestamp < 5 and value:
            return value
        try:
            value = self.admin.call("status", "--interface", self.discovery.interface)
        except RuntimeError as exc:
            value = {"available": False, "error": str(exc)}
        self._system_cache = (now, value)
        return value

    def state(self) -> dict[str, Any]:
        return {**self.discovery.snapshot(), "system": self.system_status()}

    def network_plan(self, payload: dict[str, Any]) -> dict[str, Any]:
        address = str(payload.get("address", "")).strip()
        prefix = int(payload.get("prefix", 24))
        return self.admin.call(
            "network-plan",
            "--interface",
            self.discovery.interface,
            "--address",
            address,
            "--prefix",
            str(prefix),
        )

    def network_apply(self, payload: dict[str, Any]) -> dict[str, Any]:
        address = str(payload.get("address", "")).strip()
        prefix = int(payload.get("prefix", 24))
        result = self.admin.call(
            "network-apply",
            "--interface",
            self.discovery.interface,
            "--address",
            address,
            "--prefix",
            str(prefix),
        )
        if result.get("applied") or result.get("reason") == "already_configured":
            self.discovery.interface_info = self.discovery._read_interface_info()
        self._system_cache = (0, {})
        return result

    def _base_config(self) -> dict[str, Any]:
        if not self.config_path.exists():
            return {}
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    def build_pending_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        assignments = payload.get("assignments", [])
        if not isinstance(assignments, list) or len(assignments) != 3:
            raise ValueError("需要确认三台设备")
        expected_roles = {"unit", "b1", "b2"}
        roles = {str(item.get("role", "")) for item in assignments}
        ips = [str(item.get("ip", "")) for item in assignments]
        if roles != expected_roles or len(set(ips)) != 3:
            raise ValueError("单元门、B1、B2 必须各选择一次")

        snapshot = self.discovery.snapshot()
        records = {item["ip"]: item for item in snapshot["associated"]}
        if any(ip not in records for ip in ips):
            raise ValueError("只能保存通过当前室内机真实来电确认的设备")
        if any(not records[ip].get("door_id_type") for ip in ips):
            raise ValueError("门口机设备标识尚未学习完整")
        indoor_ids = {str(records[ip].get("indoor_id_type", "")) for ip in ips}
        indoor_ids.discard("")
        if len(indoor_ids) != 1:
            raise ValueError("三台设备的室内机身份不一致")
        indoor_id_type = indoor_ids.pop()

        mqtt = payload.get("mqtt", {})
        if not isinstance(mqtt, dict):
            raise ValueError("MQTT 配置无效")
        mqtt_host = str(mqtt.get("host", "")).strip()
        topic_prefix = str(mqtt.get("topic_prefix", "")).strip()
        if not mqtt_host or not topic_prefix:
            raise ValueError("MQTT 地址和主题前缀不能为空")

        base = self._base_config()
        base["mqtt"] = {
            "host": mqtt_host,
            "port": int(mqtt.get("port", 1883)),
            "username": str(mqtt.get("username", "")),
            "password": str(mqtt.get("password", "")),
            "topic_prefix": topic_prefix,
            "event_suffix": "event",
            "incoming_call_repeat_s": 1,
        }
        base.setdefault(
            "udp",
            {"control_port": 14301, "video_port": 31410, "audio_port": 31420, "audio_uplink_input_port": 31521},
        )
        base.setdefault("rtp", {"video_payload": 98, "video_clock_rate": 90000})
        base.setdefault(
            "rtsp",
            {"host": "", "video_port": 8554, "audio_port": 8555, "audio_udp_port": 31520, "video_mount": "/video", "audio_mount": "/audio"},
        )
        base["indoor_id_type"] = indoor_id_type
        base["management"] = {
            "enabled": False,
            "host": "",
            "port": 14301,
            "heartbeat_interval_s": 30,
            "id_type": "",
            "payload_tail_hex": "",
        }
        labels = {"unit": "单元门", "b1": "B1", "b2": "B2"}
        ids = {"unit": "1", "b1": "2", "b2": "3"}
        doors: dict[str, Any] = {}
        for item in assignments:
            role = str(item["role"])
            record = records[str(item["ip"])]
            doors[ids[role]] = {
                "name": labels[role],
                "ip": record["ip"],
                "mac": record["mac"],
                "id_type": record["door_id_type"],
            }
        base["doors"] = doors
        base["discovery"] = {
            "mode": "incoming-call-confirmed",
            "interface": self.discovery.interface,
            "network": snapshot["interface"]["network"],
            "saved_ms": _now_ms(),
            "status": "ready",
        }

        self.pending_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.pending_path.parent, delete=False) as handle:
            json.dump(base, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            temporary = Path(handle.name)
        os.chmod(temporary, 0o600)
        os.replace(temporary, self.pending_path)
        return {
            "saved": True,
            "path": str(self.pending_path),
            "doors": {door_id: {"name": door["name"], "ip": door["ip"]} for door_id, door in doors.items()},
            "mqtt": {"host": mqtt_host, "port": base["mqtt"]["port"], "topic_prefix": topic_prefix},
        }

    def activate(self) -> dict[str, Any]:
        result = self.admin.call("config-activate")
        self._system_cache = (0, {})
        return result


class SetupHandler(BaseHTTPRequestHandler):
    server_version = "MiliDoorSetup/0.2"

    @property
    def app(self) -> SetupApplication:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[setup-web] {self.address_string()} {fmt % args}", flush=True)

    def _json_response(
        self,
        data: Any,
        status: HTTPStatus = HTTPStatus.OK,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 128 * 1024:
            raise ValueError("请求内容过大")
        body = self.rfile.read(length)
        return json.loads(body.decode("utf-8")) if body else {}

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/api/"):
            if path == "/api/state":
                self._json_response(self.app.state())
                return
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if path == "/":
            path = "/index.html"
        relative = Path(path.lstrip("/"))
        if ".." in relative.parts:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        target = (self.app.root / relative).resolve()
        if self.app.root.resolve() not in target.parents or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        body = target.read_bytes()
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{mime}; charset=utf-8" if mime.startswith("text/") else mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/api/network/plan":
                self._json_response(self.app.network_plan(self._read_json()))
                return
            if path == "/api/network/apply":
                self._json_response(self.app.network_apply(self._read_json()))
                return
            if path == "/api/network/confirm":
                self._json_response(self.app.admin.call("network-confirm"))
                return
            if path == "/api/network/rollback":
                self._json_response(self.app.admin.call("network-rollback"))
                return
            if path == "/api/scan":
                started = self.app.discovery.start_scan()
                self._json_response({"started": started}, HTTPStatus.ACCEPTED)
                return
            if path == "/api/associations/reset":
                self.app.discovery.reset_associations()
                self._json_response({"reset": True})
                return
            if path == "/api/config/save":
                self._json_response(self.app.build_pending_config(self._read_json()))
                return
            if path == "/api/config/activate":
                self._json_response(self.app.activate())
                return
            self.send_error(HTTPStatus.NOT_FOUND)
        except (ValueError, json.JSONDecodeError) as exc:
            self._json_response({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._json_response({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)


def main() -> None:
    parser = argparse.ArgumentParser(description="Mili door guided setup web application")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--interface", default="eth0")
    parser.add_argument("--config", default="")
    parser.add_argument("--state-dir", default="/var/lib/mili-door-setup")
    parser.add_argument("--admin-helper", default="/usr/local/libexec/mili-door-admin")
    parser.add_argument("--admin-dry-run", action="store_true")
    args = parser.parse_args()

    setup_dir = Path(__file__).resolve().parent
    project = setup_dir.parent
    state_dir = Path(args.state_dir).resolve()
    config_path = Path(args.config).resolve() if args.config else project / "config.json"
    application = SetupApplication(
        setup_dir / "web",
        args.interface,
        config_path,
        state_dir / "pending-config.json",
        AdminClient(Path(args.admin_helper), force_dry_run=args.admin_dry_run),
    )
    server = ThreadingHTTPServer((args.host, args.port), SetupHandler)
    server.app = application  # type: ignore[attr-defined]
    print(f"Mili Door Setup: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
