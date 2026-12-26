import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Force the warm deterministic reply (no live Claude CLI / network) so chat tests
# are hermetic and fast. The real server runs with the live brain ON by default.
os.environ.setdefault("CAPTAIN_DISABLE_LIVE", "1")

from director.app import Harness  # noqa: E402
from director.config import load_config  # noqa: E402


@pytest.fixture
def cfg():
    return load_config()


@pytest.fixture
def harness(tmp_path):
    return Harness(db_path=str(tmp_path / "test.db"))
