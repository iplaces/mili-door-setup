import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from setup.admin_helper import (
    AdminPaths,
    _connection_snapshot,
    activate_config,
    apply_network,
    confirm_network,
    network_plan,
    validate_address,
    validate_gateway_config,
)


class FakeRunner:
    def __init__(self) -> None:
        self.calls = []

    def run(self, args, *, check=True):
        command = list(args)
        self.calls.append((command, check))
        if command[:5] == ["ip", "-j", "addr", "show", "dev"]:
            output = json.dumps([{"addr_info": [{"family": "inet", "local": "10.42.0.40", "prefixlen": 24}]}])
        elif command[:3] == ["nmcli", "-g", "GENERAL.CONNECTION"]:
            output = "Wired connection 1\n"
        elif command[:2] == ["nmcli", "-g"]:
            output = "manual\n10.42.0.40/24\n\n\nno\n"
        else:
            output = ""
        return subprocess.CompletedProcess(command, 0, output, "")


class FailedStartRunner(FakeRunner):
    def run(self, args, *, check=True):
        result = super().run(args, check=check)
        command = list(args)
        if command[:3] == ["systemctl", "enable", "--now"]:
            return subprocess.CompletedProcess(command, 1, "", "start failed")
        if command[:2] == ["systemctl", "is-active"]:
            return subprocess.CompletedProcess(command, 3, "failed\n", "")
        return result


def valid_config():
    return {
        "mqtt": {"host": "192.168.1.10", "port": 1883, "topic_prefix": "mili/door"},
        "indoor_id_type": "0000000031",
        "doors": {
            "1": {"name": "单元门", "ip": "10.42.0.2", "id_type": "0000000132"},
            "2": {"name": "B1", "ip": "10.42.0.3", "id_type": "0000000232"},
            "3": {"name": "B2", "ip": "10.42.0.4", "id_type": "0000000332"},
        },
    }


class NetworkAdminTests(unittest.TestCase):
    def test_rejects_public_address_and_wrong_interface(self) -> None:
        with self.assertRaises(ValueError):
            validate_address("8.8.8.8", 24)
        with self.assertRaisesRegex(ValueError, "configured door interface"):
            network_plan(FakeRunner(), interface="wlan0", address="10.42.0.40", prefix=24)

    def test_same_address_is_noop(self) -> None:
        result = apply_network(
            FakeRunner(),
            AdminPaths(Path("/tmp/unused"), Path("/tmp/unused")),
            interface="eth0",
            address="10.42.0.40",
            prefix=24,
            dry_run=False,
        )
        self.assertFalse(result["applied"])
        self.assertEqual(result["reason"], "already_configured")

    def test_networkmanager_snapshot_preserves_empty_fields(self) -> None:
        snapshot = _connection_snapshot(FakeRunner(), "Wired connection 1")
        self.assertEqual(snapshot["ipv4.method"], "manual")
        self.assertEqual(snapshot["ipv4.addresses"], "10.42.0.40/24")
        self.assertEqual(snapshot["ipv4.gateway"], "")
        self.assertEqual(snapshot["ipv4.dns"], "")
        self.assertEqual(snapshot["ipv4.never-default"], "no")

    def test_dry_run_does_not_execute_nmcli_modify(self) -> None:
        runner = FakeRunner()
        result = apply_network(
            runner,
            AdminPaths(Path("/tmp/unused"), Path("/tmp/unused")),
            interface="eth0",
            address="10.42.0.41",
            prefix=24,
            dry_run=True,
        )
        self.assertTrue(result["dry_run"])
        self.assertFalse(any(call[0][:3] == ["nmcli", "connection", "modify"] for call in runner.calls))

    def test_confirm_removes_backup_after_canceling_timer(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = AdminPaths(Path(directory), Path(directory))
            paths.network_backup.parent.mkdir(parents=True)
            paths.network_backup.write_text("{}", encoding="utf-8")
            runner = FakeRunner()
            confirm_network(runner, paths)
            self.assertFalse(paths.network_backup.exists())
            self.assertEqual(runner.calls[0][0][:2], ["systemctl", "stop"])


class ConfigAdminTests(unittest.TestCase):
    def test_accepts_exact_three_door_config(self) -> None:
        result = validate_gateway_config(valid_config())
        self.assertTrue(result["valid"])

    def test_rejects_gate_or_fourth_door(self) -> None:
        config = valid_config()
        config["doors"]["4"] = {"ip": "10.99.0.2", "id_type": "0000000432"}
        with self.assertRaisesRegex(ValueError, "exactly"):
            validate_gateway_config(config)

    def test_rejects_duplicate_door_addresses(self) -> None:
        config = valid_config()
        config["doors"]["3"]["ip"] = config["doors"]["2"]["ip"]
        with self.assertRaisesRegex(ValueError, "unique"):
            validate_gateway_config(config)

    def test_activation_dry_run_never_calls_systemctl(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = AdminPaths(root / "state", root / "gateway")
            paths.pending_config.parent.mkdir(parents=True)
            paths.pending_config.write_text(json.dumps(valid_config()), encoding="utf-8")
            runner = FakeRunner()
            result = activate_config(runner, paths, dry_run=True)
            self.assertTrue(result["dry_run"])
            self.assertEqual(runner.calls, [])

    def test_failed_start_restores_previous_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = AdminPaths(root / "state", root / "gateway")
            paths.pending_config.parent.mkdir(parents=True)
            paths.active_config.parent.mkdir(parents=True)
            old_config = valid_config()
            old_config["mqtt"]["host"] = "old-broker"
            paths.active_config.write_text(json.dumps(old_config), encoding="utf-8")
            paths.pending_config.write_text(json.dumps(valid_config()), encoding="utf-8")
            runner = FailedStartRunner()

            with patch("setup.admin_helper.time.sleep"), self.assertRaisesRegex(RuntimeError, "restored"):
                activate_config(runner, paths, dry_run=False)

            restored = json.loads(paths.active_config.read_text(encoding="utf-8"))
            self.assertEqual(restored["mqtt"]["host"], "old-broker")
            self.assertTrue(any(call[0][:2] == ["systemctl", "restart"] for call in runner.calls))


if __name__ == "__main__":
    unittest.main()
