import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "setup" / "install.sh"


class InstallScriptTests(unittest.TestCase):
    def test_door_interface_is_required(self) -> None:
        result = subprocess.run(
            ["bash", str(INSTALLER), "--dry-run", "--skip-deps"],
            check=False,
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("Door interface is required", result.stderr)

    def test_installer_has_no_board_specific_interface_default(self) -> None:
        content = INSTALLER.read_text(encoding="utf-8")

        self.assertIn('DOOR_INTERFACE="${MILI_DOOR_INTERFACE:-}"', content)
        self.assertNotIn('MILI_DOOR_INTERFACE:-eth0', content)


if __name__ == "__main__":
    unittest.main()
