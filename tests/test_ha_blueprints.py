import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BLUEPRINT_DIR = ROOT / "home-assistant" / "blueprints" / "automation" / "mili_door"


class HomeAssistantBlueprintTests(unittest.TestCase):
    def test_call_blueprint_maps_all_three_doors(self) -> None:
        content = (BLUEPRINT_DIR / "mqtt_calls_to_xiaomi_virtual_event.yaml").read_text()

        self.assertIn("'1': 'mili_unit_call'", content)
        self.assertIn("'2': 'mili_b1_call'", content)
        self.assertIn("'3': 'mili_b2_call'", content)
        self.assertIn("event_type == 'incoming_call'", content)
        self.assertIn("mode: single", content)

    def test_control_blueprint_uses_a_fixed_allowlist(self) -> None:
        content = (BLUEPRINT_DIR / "xiaomi_virtual_event_to_mqtt.yaml").read_text()

        expected = {
            "mili_unit_unlock": ("/1", "unlock"),
            "mili_b1_unlock": ("/2", "unlock"),
            "mili_b2_unlock": ("/3", "unlock"),
            "mili_answer": ("/current", "answer"),
            "mili_hangup": ("/current", "hangup"),
        }
        for event_name, (topic_suffix, payload) in expected.items():
            self.assertIn(event_name, content)
            self.assertIn(f'{{{{ mqtt_topic_prefix }}}}{topic_suffix}', content)
            self.assertIn(f'payload: "{payload}"', content)

        self.assertIn("default: false", content)
        self.assertNotIn("payload: \"{{ event_name }}\"", content)


if __name__ == "__main__":
    unittest.main()
