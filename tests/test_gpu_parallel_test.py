import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from gpu_parallel_test import choose_level  # noqa: E402


@pytest.mark.parametrize(
    "seconds, level",
    [
        ({1: 100.0, 2: 90.0, 4: 85.0}, 1),  # under 25% faster
        ({1: 100.0, 2: 80.0, 4: 78.0}, 2),  # exactly 1.25x, and 4 barely better
        ({1: 100.0, 2: 70.0, 4: 50.0}, 4),
    ],
)
def test_choose_level(seconds, level):
    assert choose_level(seconds) == level
