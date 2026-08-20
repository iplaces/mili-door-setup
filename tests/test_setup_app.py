import json
import socket
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from setup.app import DiscoveryEngine, SetupApplication, classify_mac, derive_scan_network
from protocol import build_management_heartbeat


class FakeDiscovery:
    interface = "eth0"

    def __init__(self) -> None:
        self.records = [
            {
                "ip": f"10.42.0.{index + 1}",
                "mac": f"00:55:55:06:00:0{index}",
                "door_id_type": f"0000000{index}32",
                "indoor_id_type": "0000000031",
            }
            for index in range(1, 4)
        ]

    def snapshot(self):
        return {
            "associated": self.records,
            "interface": {"network": "10.42.0.0/24"},
        }


class SetupDiscoveryTests(unittest.TestCase):
    def test_network_is_derived_from_interface(self) -> None:
        network = derive_scan_network("10.31.8.44", 24)
        self.assertEqual(str(network), "10.31.8.0/24")

    def test_mac_profiles_are_advisory_only(self) -> None:
        self.assertEqual(classify_mac("00:55:55:06:00:01"), "unit_door")
        self.assertEqual(classify_mac("00:55:55:05:00:02"), "indoor")
        self.assertEqual(classify_mac("02:00:00:00:00:03"), "other")

    def test_real_incoming_call_is_not_blocked_by_mac_profile(self) -> None:
        engine = DiscoveryEngine.__new__(DiscoveryEngine)
        engine.interface_info = {
            "address": "10.42.0.10",
            "mac": "02:00:00:00:00:10",
        }
        engine.devices = {}
        engine.associated_ips = {}
        engine.observed_targets = set()
        engine.lock = threading.RLock()

        source_mac = bytes.fromhex("020000000003")
        ethernet = bytes.fromhex("020000000010") + source_mac + struct.pack("!H", 0x0800)
        ip_header = bytearray(20)
        ip_header[0] = 0x45
        ip_header[9] = socket.IPPROTO_UDP
        ip_header[12:16] = socket.inet_aton("10.42.0.3")
        ip_header[16:20] = socket.inet_aton("10.42.0.10")
        payload = b"call"
        udp = struct.pack("!HHHH", 14301, 14301, 8 + len(payload), 0) + payload
        frame = ethernet + bytes(ip_header) + udp
        invite = SimpleNamespace(door_id_type=b"abcde", user_id_type=b"fghij")

        with patch("setup.app.parse_ctrl_packet", return_value=object()), patch(
            "setup.app.parse_call_invite", return_value=invite
        ):
            engine._parse_frame(frame)

        self.assertIn("10.42.0.3", engine.associated_ips)

    def test_management_heartbeat_requires_user_specific_tail(self) -> None:
        with self.assertRaisesRegex(ValueError, "payload tail"):
            build_management_heartbeat(
                msg_id=1,
                management_id_type=bytes.fromhex("0000000020"),
                payload_tail=b"",
            )
        packet = build_management_heartbeat(
            msg_id=1,
            management_id_type=bytes.fromhex("0000000020"),
            payload_tail=bytes.fromhex("aaff62000000"),
        )
        self.assertIn(bytes.fromhex("0000000020"), packet)


class ConfigBuilderTests(unittest.TestCase):
    def test_builds_exactly_three_call_confirmed_doors(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base_path = root / "config.json"
            base_path.write_text(json.dumps({"doors": {"4": {"name": "大门"}}}), encoding="utf-8")
            app = SetupApplication.__new__(SetupApplication)
            app.config_path = base_path
            app.pending_path = root / "pending.json"
            app.discovery = FakeDiscovery()

            result = app.build_pending_config(
                {
                    "assignments": [
                        {"ip": "10.42.0.2", "role": "unit"},
                        {"ip": "10.42.0.3", "role": "b1"},
                        {"ip": "10.42.0.4", "role": "b2"},
                    ],
                    "mqtt": {"host": "192.168.1.10", "port": 1883, "topic_prefix": "mili/door"},
                }
            )

            config = json.loads(app.pending_path.read_text(encoding="utf-8"))
            self.assertTrue(result["saved"])
            self.assertEqual(set(config["doors"]), {"1", "2", "3"})
            self.assertEqual(config["doors"]["1"]["name"], "单元门")
            self.assertEqual(config["doors"]["2"]["name"], "B1")
            self.assertEqual(config["doors"]["3"]["name"], "B2")
            self.assertEqual(config["indoor_id_type"], "0000000031")
            self.assertFalse(config["management"]["enabled"])

    def test_rejects_device_not_confirmed_by_incoming_call(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = SetupApplication.__new__(SetupApplication)
            app.config_path = root / "missing.json"
            app.pending_path = root / "pending.json"
            app.discovery = FakeDiscovery()
            with self.assertRaisesRegex(ValueError, "真实来电"):
                app.build_pending_config(
                    {
                        "assignments": [
                            {"ip": "10.42.0.2", "role": "unit"},
                            {"ip": "10.42.0.3", "role": "b1"},
                            {"ip": "10.42.0.99", "role": "b2"},
                        ],
                        "mqtt": {"host": "broker", "topic_prefix": "mili/door"},
                    }
                )


if __name__ == "__main__":
    unittest.main()
