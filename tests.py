"""Run the offline suite from the project root or via unittest discovery."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "tests")]


def load_tests(loader, tests, pattern):
    return unittest.TestLoader().discover(str(ROOT / "tests"), pattern="test_*.py")


if __name__ == "__main__":
    unittest.main()
