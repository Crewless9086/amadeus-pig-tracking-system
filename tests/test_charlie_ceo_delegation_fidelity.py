"""Keep synthetic product-function checks isolated from the remaining test suite."""
from pathlib import Path
import subprocess
import sys
import unittest


class CharlieCeoDelegationFidelityTests(unittest.TestCase):
    def test_scoped_delegation_source_boundaries(self):
        root = Path(__file__).resolve().parents[1]
        fixture = root / "tests" / "fixtures" / "charlie_ceo_delegation_checks.py"
        result = subprocess.run([sys.executable, str(fixture), str(root)], cwd=root,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-14000:])


if __name__ == "__main__":
    unittest.main()
