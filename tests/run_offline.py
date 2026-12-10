"""Offline tests: safety rules, policy, modes, approvals. They use a throw-away data folder, never the real one.

    .venv\\Scripts\\python.exe tests\\run_offline.py
"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

if __name__ == "__main__":
    tmp = tempfile.mkdtemp(prefix="pmcp-test-")
    os.environ["PERSONAL_MCP_DATA"] = tmp
    os.environ["FILEFINDER_DATA"] = os.path.join(tmp, "filefinder")   # never the person's real file index
    try:
        suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), pattern="test_*.py", top_level_dir=str(ROOT))
        ok = unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    sys.exit(0 if ok else 1)
