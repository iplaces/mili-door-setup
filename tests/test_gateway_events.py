import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
GATEWAY = ROOT / "gateway.py"


class GatewayEventTests(unittest.TestCase):
    def test_unlock_handler_reports_dispatch_and_failure(self) -> None:
        tree = ast.parse(GATEWAY.read_text(encoding="utf-8"))
        handler = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "_handle_cmd"
        )
        string_constants = {
            node.value
            for node in ast.walk(handler)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }

        self.assertIn("unlock_dispatched", string_constants)
        self.assertIn("unlock_failed", string_constants)
        self.assertIn("missing_device_mapping", string_constants)
        self.assertIn("udp_send_failed", string_constants)


if __name__ == "__main__":
    unittest.main()
