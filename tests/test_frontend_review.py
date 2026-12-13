"""Run the memory review interaction contract in the standard pytest/CI suite."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_memory_review_panel():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js unavailable')
    script = Path(__file__).with_name('frontend_review.cjs')
    subprocess.run([node, str(script)], check=True, timeout=20)
