#!/usr/bin/env python3
"""Restricted privileged operations for the Mili Door setup service."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence


SYSTEM_CONFIG = Path("/etc/mili-door/setup.json")
DEFAULT_INTERFACE = "eth0"
GATEWAY_SERVICE = "mili-door-gateway.service"
SETUP_SERVICE = "mili-door-setup.service"
ROLLBACK_UNIT = "mili-door-network-rollback"
SETUP_STOP_UNIT = "mili-door-setup-stop"
INSTALLED_HELPER = "/usr/local/libexec/mili-door-admin"
ID_TYPE_RE = re.compile(r"^[0-9a-fA-F]{10}$")
INTERFACE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,32}$")


@dataclass(frozen=True)
class AdminPaths:
    state_dir: Path = Path("/var/lib/mili-door-setup")
    gateway_dir: Path = Path("/opt/mili-door")

    @property
    def network_backup(self) -> Path:
        return self.state_dir / "admin" / "network-backup.json"

    @property
    def pending_config(self) -> Path:
        return self.state_dir / "pending-config.json"

    @property
    def active_config(self) -> Path:
        return self.gateway_dir / "config.json"

    @property
    def config_backup(self) -> Path:
        return self.state_dir / "admin" / "config.last-known-good.json"


class CommandRunner:
    def run(self, args: Sequence[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            list(args),
            check=check,
            capture_output=True,
            text=True,
        )


def _atomic_json(path: Path, data: Any, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        temporary = Path(handle.name)
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def configured_interface() -> str:
    if not SYSTEM_CONFIG.is_file():
        return DEFAULT_INTERFACE
    data = json.loads(SYSTEM_CONFIG.read_text(encoding="utf-8"))
    interface = str(data.get("door_interface", ""))
    if not INTERFACE_RE.fullmatch(interface):
        raise ValueError("invalid door interface in system configuration")
    return interface


def validate_interface(interface: str) -> str:
    allowed_interface = configured_interface()
    if interface != allowed_interface:
        raise ValueError(f"only configured door interface {allowed_interface} may be changed")
    return interface


def validate_address(address: str, prefix: int) -> ipaddress.IPv4Interface:
    if prefix < 8 or prefix > 30:
        raise ValueError("IPv4 prefix must be between 8 and 30")
    value = ipaddress.ip_interface(f"{address}/{prefix}")
    if not isinstance(value, ipaddress.IPv4Interface) or not value.ip.is_private:
        raise ValueError("door interface must use a private IPv4 address")
    if value.ip in {value.network.network_address, value.network.broadcast_address}:
        raise ValueError("network and broadcast addresses cannot be assigned")
    return value


def _active_connection(runner: CommandRunner, interface: str) -> str:
    result = runner.run(["nmcli", "-g", "GENERAL.CONNECTION", "device", "show", interface])
    connection = result.stdout.strip()
    if not connection or connection == "--":
        raise RuntimeError(f"no active NetworkManager connection for {interface}")
    return connection


def _interface_addresses(runner: CommandRunner, interface: str) -> list[str]:
    result = runner.run(["ip", "-j", "addr", "show", "dev", interface])
    records = json.loads(result.stdout)
    if not records:
        return []
    return [
        f"{item['local']}/{item['prefixlen']}"
        for item in records[0].get("addr_info", [])
        if item.get("family") == "inet"
    ]


def network_plan(
    runner: CommandRunner,
    *,
    interface: str,
    address: str,
    prefix: int,
) -> dict[str, Any]:
    validate_interface(interface)
    requested = validate_address(address, prefix)
    current = _interface_addresses(runner, interface)
    connection = _active_connection(runner, interface)
    requested_text = str(requested)
    return {
        "interface": interface,
        "connection": connection,
        "current_addresses": current,
        "requested_address": requested_text,
        "network": str(requested.network),
        "no_change": requested_text in current,
        "gateway": "",
        "dns": "",
        "never_default": True,
    }


def _connection_snapshot(runner: CommandRunner, connection: str) -> dict[str, str]:
    fields = [
        "ipv4.method",
        "ipv4.addresses",
        "ipv4.gateway",
        "ipv4.dns",
        "ipv4.never-default",
    ]
    result = runner.run(["nmcli", "-g", ",".join(fields), "connection", "show", connection])
    values = result.stdout.rstrip("\n").splitlines()
    values += [""] * (len(fields) - len(values))
    return dict(zip(fields, values))


def apply_network(
    runner: CommandRunner,
    paths: AdminPaths,
    *,
    interface: str,
    address: str,
    prefix: int,
    dry_run: bool,
) -> dict[str, Any]:
    plan = network_plan(runner, interface=interface, address=address, prefix=prefix)
    if plan["no_change"]:
        return {**plan, "applied": False, "reason": "already_configured"}

    commands = [
        [
            "nmcli",
            "connection",
            "modify",
            plan["connection"],
            "ipv4.method",
            "manual",
            "ipv4.addresses",
            plan["requested_address"],
            "ipv4.gateway",
            "",
            "ipv4.dns",
            "",
            "ipv4.never-default",
            "yes",
        ],
        ["nmcli", "connection", "up", plan["connection"]],
    ]
    if dry_run:
        return {**plan, "applied": False, "dry_run": True, "commands": commands}

    arping = shutil.which("arping")
    if arping:
        duplicate = runner.run(
            [arping, "-D", "-q", "-c", "2", "-I", interface, address],
            check=False,
        )
        if duplicate.returncode != 0:
            raise RuntimeError("requested IPv4 address is already in use; disconnect the original indoor unit")

    backup = {
        "interface": interface,
        "connection": plan["connection"],
        "properties": _connection_snapshot(runner, plan["connection"]),
        "created_at": int(time.time()),
    }
    _atomic_json(paths.network_backup, backup)
    for command in commands:
        runner.run(command)
    runner.run(
        [
            "systemd-run",
            f"--unit={ROLLBACK_UNIT}",
            "--on-active=90s",
            INSTALLED_HELPER,
            "network-rollback",
            "--automatic",
        ]
    )
    return {**plan, "applied": True, "rollback_seconds": 90}


def rollback_network(runner: CommandRunner, paths: AdminPaths) -> dict[str, Any]:
    if not paths.network_backup.exists():
        return {"rolled_back": False, "reason": "no_backup"}
    backup = json.loads(paths.network_backup.read_text(encoding="utf-8"))
    validate_interface(str(backup.get("interface", "")))
    connection = str(backup["connection"])
    properties = backup["properties"]
    command = ["nmcli", "connection", "modify", connection]
    for key in ("ipv4.method", "ipv4.addresses", "ipv4.gateway", "ipv4.dns", "ipv4.never-default"):
        command.extend([key, str(properties.get(key, ""))])
    runner.run(command)
    runner.run(["nmcli", "connection", "up", connection])
    paths.network_backup.unlink(missing_ok=True)
    return {"rolled_back": True, "connection": connection}


def confirm_network(runner: CommandRunner, paths: AdminPaths) -> dict[str, Any]:
    runner.run(["systemctl", "stop", f"{ROLLBACK_UNIT}.timer"], check=False)
    runner.run(["systemctl", "stop", f"{ROLLBACK_UNIT}.service"], check=False)
    paths.network_backup.unlink(missing_ok=True)
    return {"confirmed": True}


def validate_gateway_config(data: dict[str, Any]) -> dict[str, Any]:
    mqtt = data.get("mqtt")
    if not isinstance(mqtt, dict) or not str(mqtt.get("host", "")).strip():
        raise ValueError("mqtt.host is required")
    if not str(mqtt.get("topic_prefix", "")).strip():
        raise ValueError("mqtt.topic_prefix is required")
    mqtt_port = int(mqtt.get("port", 1883))
    if mqtt_port < 1 or mqtt_port > 65535:
        raise ValueError("mqtt.port must be between 1 and 65535")
    indoor_id = str(data.get("indoor_id_type", ""))
    if not ID_TYPE_RE.fullmatch(indoor_id):
        raise ValueError("indoor_id_type must be 5 bytes of hex")
    doors = data.get("doors")
    if not isinstance(doors, dict) or set(doors) != {"1", "2", "3"}:
        raise ValueError("config must contain exactly doors.1, doors.2 and doors.3")
    addresses: set[str] = set()
    for door_id in ("1", "2", "3"):
        door = doors[door_id]
        if not isinstance(door, dict):
            raise ValueError(f"doors.{door_id} must be an object")
        address = str(door.get("ip", ""))
        parsed_address = ipaddress.ip_address(address)
        if not isinstance(parsed_address, ipaddress.IPv4Address):
            raise ValueError(f"doors.{door_id}.ip must be IPv4")
        if address in addresses:
            raise ValueError("door IP addresses must be unique")
        addresses.add(address)
        if not ID_TYPE_RE.fullmatch(str(door.get("id_type", ""))):
            raise ValueError(f"doors.{door_id}.id_type must be 5 bytes of hex")
    return {"valid": True, "door_ips": sorted(addresses)}


def activate_config(
    runner: CommandRunner,
    paths: AdminPaths,
    *,
    dry_run: bool,
) -> dict[str, Any]:
    if not paths.pending_config.is_file():
        raise RuntimeError(f"pending config not found: {paths.pending_config}")
    data = json.loads(paths.pending_config.read_text(encoding="utf-8"))
    validation = validate_gateway_config(data)
    if dry_run:
        return {
            **validation,
            "activated": False,
            "dry_run": True,
            "target": str(paths.active_config),
            "would_restart": GATEWAY_SERVICE,
        }

    paths.config_backup.parent.mkdir(parents=True, exist_ok=True)
    had_active_config = paths.active_config.exists()
    if had_active_config:
        shutil.copy2(paths.active_config, paths.config_backup)
    paths.active_config.parent.mkdir(parents=True, exist_ok=True)
    owner_source = paths.active_config if paths.active_config.exists() else paths.active_config.parent
    owner = owner_source.stat()
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=paths.active_config.parent, delete=False) as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        temporary = Path(handle.name)
    os.chown(temporary, owner.st_uid, owner.st_gid)
    os.chmod(temporary, 0o640)
    os.replace(temporary, paths.active_config)

    started = runner.run(["systemctl", "enable", "--now", GATEWAY_SERVICE], check=False)
    time.sleep(2)
    active = runner.run(["systemctl", "is-active", GATEWAY_SERVICE], check=False)
    if started.returncode != 0 or active.returncode != 0:
        if had_active_config and paths.config_backup.exists():
            shutil.copy2(paths.config_backup, paths.active_config)
            runner.run(["systemctl", "restart", GATEWAY_SERVICE], check=False)
        else:
            paths.active_config.unlink(missing_ok=True)
            runner.run(["systemctl", "stop", GATEWAY_SERVICE], check=False)
        raise RuntimeError("gateway failed after activation; previous config restored")
    runner.run(["systemctl", "disable", SETUP_SERVICE], check=False)
    runner.run(
        [
            "systemd-run",
            f"--unit={SETUP_STOP_UNIT}",
            "--on-active=5s",
            "systemctl",
            "stop",
            SETUP_SERVICE,
        ],
        check=False,
    )
    return {
        **validation,
        "activated": True,
        "service": GATEWAY_SERVICE,
        "setup_stops_in_seconds": 5,
    }


def system_status(runner: CommandRunner, interface: str) -> dict[str, Any]:
    validate_interface(interface)
    services = {}
    for service in (SETUP_SERVICE, GATEWAY_SERVICE):
        result = runner.run(["systemctl", "is-active", service], check=False)
        services[service] = result.stdout.strip() or "unknown"
    return {
        "interface": interface,
        "addresses": _interface_addresses(runner, interface),
        "services": services,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Restricted Mili Door administrator helper")
    subparsers = parser.add_subparsers(dest="command", required=True)

    status = subparsers.add_parser("status")
    status.add_argument("--interface", default=DEFAULT_INTERFACE)

    plan = subparsers.add_parser("network-plan")
    plan.add_argument("--interface", default=DEFAULT_INTERFACE)
    plan.add_argument("--address", required=True)
    plan.add_argument("--prefix", required=True, type=int)

    apply = subparsers.add_parser("network-apply")
    apply.add_argument("--interface", default=DEFAULT_INTERFACE)
    apply.add_argument("--address", required=True)
    apply.add_argument("--prefix", required=True, type=int)
    apply.add_argument("--dry-run", action="store_true")

    rollback = subparsers.add_parser("network-rollback")
    rollback.add_argument("--automatic", action="store_true")
    subparsers.add_parser("network-confirm")

    activate = subparsers.add_parser("config-activate")
    activate.add_argument("--dry-run", action="store_true")
    return parser


def dispatch(args: argparse.Namespace, runner: CommandRunner, paths: AdminPaths) -> dict[str, Any]:
    if args.command == "status":
        return system_status(runner, args.interface)
    if args.command == "network-plan":
        return network_plan(runner, interface=args.interface, address=args.address, prefix=args.prefix)
    if args.command == "network-apply":
        return apply_network(
            runner,
            paths,
            interface=args.interface,
            address=args.address,
            prefix=args.prefix,
            dry_run=args.dry_run,
        )
    if args.command == "network-rollback":
        return rollback_network(runner, paths)
    if args.command == "network-confirm":
        return confirm_network(runner, paths)
    if args.command == "config-activate":
        return activate_config(runner, paths, dry_run=args.dry_run)
    raise ValueError(f"unsupported command: {args.command}")


def main() -> None:
    if os.geteuid() != 0:
        print(json.dumps({"ok": False, "error": "administrator helper must run as root"}))
        raise SystemExit(1)
    parser = build_parser()
    args = parser.parse_args()
    paths = AdminPaths()
    try:
        result = dispatch(args, CommandRunner(), paths)
        print(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
