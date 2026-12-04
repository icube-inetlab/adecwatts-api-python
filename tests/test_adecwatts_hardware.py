"""Opt-in tier ``adecwatts``: a real MV2 over USB (``--run-adecwatts``).

Needs ``ADECWATTS_TEST_CONFIG``: the TOML of the device on this host (its
``port`` the device path, the declared topology the real one). Read only: the
driver never writes to the port. Never run in CI.
"""

import json
import os
from pathlib import Path

import pytest
from adecwatts_streams import run_cli, t_us

pytestmark = pytest.mark.adecwatts


@pytest.fixture
def config() -> Path:
    path = os.environ.get("ADECWATTS_TEST_CONFIG")
    if not path:
        pytest.skip("set ADECWATTS_TEST_CONFIG to the TOML of the connected MV2")
    return Path(path)


def test_check_sees_the_declared_topology(config):
    out = run_cli("check", "--config", str(config), "--seconds", "2", timeout=60)
    assert out.returncode == 0, out.stderr
    assert b"check: ok" in out.stdout


def test_a_short_rich_read(config, tmp_path):
    target = tmp_path / "run.ndjson"
    out = run_cli("read", "--config", str(config), "--seconds", "3", "-o", str(target), timeout=60)
    assert out.returncode == 0, out.stderr
    lines = target.read_text().splitlines()
    recs = [json.loads(line) for line in lines]
    assert recs[0]["record"] == "run" and recs[-1]["record"] == "summary"
    assert recs[-1]["end_reason"] == "seconds"
    assert 250 <= recs[-1]["frames"]["accepted"] <= 350  # 100 half-cycles/s at 50 Hz
    stamps = [t_us(line) for line in lines]
    assert stamps == sorted(stamps)
